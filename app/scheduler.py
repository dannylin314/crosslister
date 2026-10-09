"""Background sale-detection jobs (APScheduler, in-process).

- eBay: poll the Fulfillment API for orders (safe API, on by default).
- Vinted: poll item pages over plain HTTP (no browser/login) for sold status;
  OFF by default (set vinted.poll_interval_minutes > 0 to enable) given the
  user's IP-throttle/ban caution.

Both feed app.sales.process_sale, which decrements stock and cross-delists.
"""
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import load_yaml
from app.db import session_scope
from app.models import Item, Listing, ListingStatus, NOT_LIVE, Platform
from app.notifier import get_notifier
from app.sales import process_sale

_scheduler = None


def _ebay_cfg():
    return load_yaml().get("ebay", {}) or {}


def _vinted_cfg():
    return load_yaml().get("vinted", {}) or {}


def poll_ebay_sales() -> None:
    """Detect eBay sales by each listing's authoritative soldQuantity, so a
    multi-quantity listing is counted unit-by-unit (not treated as sold out on
    the first sale, which used to under-count and cause oversells)."""
    try:
        from app.routes.ebay import get_adapter
        from app.sales import reconcile_ebay_orders, reconcile_ebay_sales
        adapter = get_adapter()
        if not adapter.auth.connected:
            return
    except Exception as exc:
        get_notifier().send(f"eBay sale poll failed: {exc}")
        return

    # The same stock sits on two eBay accounts for exposure, so a sale on one
    # has to END the copy on the other — for real, not as a notification.
    # Withdrawing an offer is a safe API call, so it runs unattended.
    ebay_delist = _ebay_delist_any_account()
    try:
        with session_scope() as s:
            reconcile_ebay_sales(s, adapter, ebay_delist=ebay_delist)
            # Listings made by hand on eBay have no offer, so the poll above
            # never sees them — nearly half the live ones. Orders cover those.
            reconcile_ebay_orders(s, adapter, ebay_delist=ebay_delist)
    except Exception as exc:
        get_notifier().send(f"eBay sale reconcile failed: {exc}")

    # also catch listings ended on eBay directly (manual delete/end)
    reconcile_ebay_listings(adapter)


def reconcile_ebay_listings(adapter=None) -> int:
    """Mark eBay listings that were ended ON eBay (manually deleted/ended, not
    sold here) as ended locally. Returns how many were reconciled.

    Uses ONE GetMyeBaySelling sweep to get the set of still-active listing IDs,
    then ends any local listing not in it — instead of a GetItem per listing,
    which multiplied out to ~26k Trading calls/day and drained the shared
    5,000/day Trading pool."""
    if adapter is None:
        from app.routes.ebay import get_adapter
        adapter = get_adapter()
        if not adapter.auth.connected:
            return 0
    from app.models import ItemStatus, log_action, utcnow
    from app.platforms.ebay.adapter import EbayError, EbayQuotaError

    try:
        active_ids = adapter.active_listing_ids()
    except (EbayError, EbayQuotaError) as exc:
        get_notifier().send(f"eBay listing reconcile skipped: {exc}")
        return 0
    if not active_ids:
        return 0  # blank result — never mass-end everything on a bad/empty fetch

    # A listing on another seller's account is invisible to this sweep by
    # definition: GetMyeBaySelling only ever reports the connected account's
    # listings. Ending those would be inventing a fact from missing data.
    #
    # So compare against THIS adapter's account. The filter used to be
    # `seller_account == ""`, which stopped matching anything the day listings
    # started carrying their account — every listing ended on eBay stayed
    # "active" here, and stock looked live that wasn't.
    from app.platforms.ebay.auth import default_account
    account = getattr(getattr(adapter, "auth", None), "account", "") or ""
    labels = {account}
    if account == default_account():
        labels.add("")        # rows written before listings carried an account
    with session_scope() as s:
        pairs = [(l.id, l.platform_listing_id) for l in s.scalars(select(Listing).where(
            Listing.platform == Platform.EBAY,
            Listing.status == ListingStatus.ACTIVE,
            Listing.seller_account.in_(labels),
        ))]
    reconciled = 0
    for listing_pk, listing_id in pairs:
        if not listing_id or listing_id in active_ids:
            continue  # still active on eBay -> leave it
        with session_scope() as s:
            listing = s.get(Listing, listing_pk)
            if listing is None or listing.status != ListingStatus.ACTIVE:
                continue
            listing.status = ListingStatus.ENDED
            listing.ended_at = utcnow()
            item = s.get(Item, listing.item_id)
            if item and item.status == ItemStatus.LISTED and not any(
                x.platform != Platform.EBAY and x.status == ListingStatus.ACTIVE
                for x in item.listings
            ):
                item.transition_to(ItemStatus.UNLISTED)
            log_action(s, "ebay.ended_externally", sku=item.sku if item else "",
                       platform="ebay", detail=f"listing {listing_id} no longer active on eBay")
            get_notifier().send(
                f"eBay listing for {item.sku if item else listing_id} is no longer "
                f"active on eBay — updated locally.")
            reconciled += 1

    # Detect drafts the seller published in Seller Hub: promote to active.
    with session_scope() as s:
        drafts = [(l.id, l.offer_id) for l in s.scalars(select(Listing).where(
            Listing.platform == Platform.EBAY,
            Listing.status == ListingStatus.DRAFT,
        )) if l.offer_id]
    for listing_pk, offer_id in drafts:
        live_id = adapter.published_listing_id(offer_id)
        if not live_id:
            continue
        with session_scope() as s:
            listing = s.get(Listing, listing_pk)
            if listing is None or listing.status != ListingStatus.DRAFT:
                continue
            listing.status = ListingStatus.ACTIVE
            listing.platform_listing_id = live_id
            domain = "ebay.co.uk"
            listing.url = f"https://www.{domain}/itm/{live_id}"
            item = s.get(Item, listing.item_id)
            if item and item.status in NOT_LIVE:
                item.transition_to(ItemStatus.LISTED)
            log_action(s, "ebay.draft_published", sku=item.sku if item else "",
                       platform="ebay", detail=f"draft -> listing {live_id}")
            get_notifier().send(
                f"eBay draft for {item.sku if item else offer_id} was published — "
                f"now live and tracked.")
            reconciled += 1
    return reconciled


def poll_vinted_sales() -> None:
    """Check active Vinted listings for sold status over plain HTTP. Account-
    agnostic on purpose: an item page reports sold to anyone, no login needed,
    so one sweep covers every account's listings."""
    import time as _time

    from app.config import vinted_paused
    if vinted_paused():
        return  # suspension pause — no Vinted network activity at all
    from app import vinted_import

    with session_scope() as s:
        pairs = [(l.platform_listing_id, l.url) for l in s.scalars(select(Listing).where(
            Listing.platform == Platform.VINTED,
            Listing.status == ListingStatus.ACTIVE,
        )) if l.url]

    ebay_delist = None
    try:
        from app.routes.ebay import get_adapter
        adapter = get_adapter()
        if adapter.auth.connected:
            ebay_delist = _ebay_delist_any_account()
    except Exception:
        pass

    ages = {}
    for i, (lid, url) in enumerate(pairs):
        try:
            result = vinted_import.check_item_http(url)
            status = result["status"]
            if result["age"]:
                ages[lid] = result["age"]
        except Exception:
            status = "unknown"
        if status == "sold":
            with session_scope() as s:
                process_sale(s, Platform.VINTED, lid, ebay_delist=ebay_delist)
        if i < len(pairs) - 1:
            _time.sleep(random.uniform(2.0, 4.0))  # pace to limit IP throttle

    # the same pages carry the listing age — keep Days listed honest for free
    try:
        from app.routes.vinted import _apply_listing_ages
        _apply_listing_ages(ages)
    except Exception as exc:
        get_notifier().send(f"Days-listed refresh failed: {exc}")

    # auto-relist any multi-quantity item that sold a unit and still has stock
    # (if enabled) — runs every cycle so backlog items are picked up too.
    try:
        from app.routes.vinted import auto_relist_pending
        auto_relist_pending()
    except Exception as exc:
        get_notifier().send(f"Auto-relist sweep failed: {exc}")


def run_auto_import() -> None:
    """Scheduled wardrobe import, run for EVERY enabled Vinted account, one
    after another (never two browsers at once). Each run only detail-fetches
    listings that are new/thin since the last one, so frequent runs stay far
    below Vinted's IP throttle. Skips a cycle when the hourly action limiter is
    full or a queue job is already using the Vinted browser."""
    from app.config import vinted_paused
    if vinted_paused():
        return  # suspension pause
    try:
        from app.accounts import AccountRef, enabled_accounts
        from app.jobs import _vinted_slot_wait
        from app.models import Job
        with session_scope() as s:
            busy = s.scalar(select(Job).where(
                Job.status == "running", Job.action.like("vinted%")))
            if busy is not None:
                return  # a queue job has the browser open right now
            accounts = [AccountRef.of(a) for a in enabled_accounts(s)]
        from app.routes.vinted import run_wardrobe_import
        for account in accounts:
            if _vinted_slot_wait() > 0:
                return  # limiter full — remaining accounts wait for a later cycle
            try:
                run_wardrobe_import(account)
            except Exception as exc:  # one account's failure mustn't skip the rest
                get_notifier().send(f"Auto-import failed [{account.label}]: {exc}")
    except Exception as exc:
        get_notifier().send(f"Auto-import failed: {exc}")


def run_auto_relist() -> None:
    """Dedicated auto-relist sweep — republishes items flagged needs_relist.
    Runs more often than the hourly sold-poll so relists happen promptly, but
    only opens the browser when there's actually something pending."""
    from app.config import vinted_paused
    if vinted_paused():
        return  # suspension pause
    try:
        from app.routes.vinted import auto_relist_pending
        auto_relist_pending()
    except Exception as exc:
        get_notifier().send(f"Auto-relist sweep failed: {exc}")


def release_plan_listings() -> None:
    """Start plan entries that were waiting for the listing window.

    Cheap when there's nothing to do — one indexed query — so it can run often.
    The browser only opens if the press actually left work waiting."""
    from app.config import vinted_paused
    if vinted_paused():
        return  # suspension pause
    try:
        from app.routes.plan import release_waiting
        started = release_waiting()
        if started:
            get_notifier().send(f"Listing window open — started {started} "
                                f"listing(s) from the plan.")
    except Exception as exc:
        get_notifier().send(f"Plan release failed: {exc}")


def start_scheduler() -> None:
    global _scheduler
    import os
    if os.environ.get("CROSSLISTER_NO_WORKER"):
        return  # no background threads in tests
    ebay_every = int(_ebay_cfg().get("poll_interval_minutes", 0) or 0)
    vinted_every = int(_vinted_cfg().get("poll_interval_minutes", 0) or 0)
    jitter = int(_vinted_cfg().get("poll_jitter_minutes", 0) or 0) * 60
    auto_relist = bool(_vinted_cfg().get("auto_relist", False))
    relist_every = int(_vinted_cfg().get("relist_interval_minutes", 10) or 10)
    import_every = int(_vinted_cfg().get("import_interval_minutes", 0) or 0)
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        return

    now = datetime.now(timezone.utc)
    _scheduler = BackgroundScheduler(daemon=True)
    if ebay_every > 0:
        _scheduler.add_job(poll_ebay_sales, "interval", minutes=ebay_every,
                           next_run_time=now + timedelta(seconds=60),
                           id="ebay_sales", max_instances=1, coalesce=True)
    if vinted_every > 0:
        # first run ~75s after startup, then every vinted_every minutes
        _scheduler.add_job(poll_vinted_sales, "interval", minutes=vinted_every,
                           jitter=jitter or None,
                           next_run_time=now + timedelta(seconds=75),
                           id="vinted_sales", max_instances=1, coalesce=True)
    if auto_relist:
        # fire ~40s after startup, then every relist_every minutes
        soon = datetime.now(timezone.utc) + timedelta(seconds=40)
        _scheduler.add_job(run_auto_relist, "interval", minutes=relist_every,
                           next_run_time=soon, id="auto_relist",
                           max_instances=1, coalesce=True)
    if import_every > 0:
        # first run 5 min after startup, then every import_every minutes
        _scheduler.add_job(run_auto_import, "interval", minutes=import_every,
                           jitter=jitter or None,
                           next_run_time=now + timedelta(minutes=5),
                           id="auto_import", max_instances=1, coalesce=True)
    # Always on: without it, pressing "List next" outside listing hours would
    # leave the work waiting for good.
    _scheduler.add_job(release_plan_listings, "interval", minutes=5,
                       next_run_time=now + timedelta(seconds=90),
                       id="plan_release", max_instances=1, coalesce=True)
    _scheduler.start()


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None

def _ebay_delist_any_account():
    """The shared delist callable — see app.routes.ebay."""
    from app.routes.ebay import ebay_delist_any_account
    return ebay_delist_any_account()
