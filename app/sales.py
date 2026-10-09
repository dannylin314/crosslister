"""Sale processing shared by manual checks and the background scheduler.

When a unit sells on one platform we:
  - mark that listing sold and decrement the item's remaining stock,
  - if stock hits 0: mark the item sold and cross-delist the other platform,
  - if stock remains: eBay keeps selling from its own quantity; Vinted is
    single-quantity, so it needs relisting for the next unit (we flag it).

Cross-delist policy (deliberate, given Vinted ban-risk):
  - eBay delist is a safe API call -> automated.
  - Vinted delist needs the headed browser -> we notify rather than run it
    unattended; the user delists with one click.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Platform,
    log_action,
    utcnow,
)
from app.notifier import Notifier, get_notifier


def _active_listing(item: Item, platform: Platform) -> Listing | None:
    for listing in item.listings:
        if listing.platform == platform and listing.status == ListingStatus.ACTIVE:
            return listing
    return None


def push_ebay_quantity(session: Session, item: Item,
                       notifier: Notifier | None = None) -> bool:
    """Sync the item's remaining stock to EVERY active eBay listing of it (safe
    API, no browser). eBay only learns about eBay sales by itself — Vinted
    sales and manual stock edits drift unless pushed. No-op without a listing.

    Every one, because the same stock is listed on both seller accounts for
    exposure. Pushing to only the first left the other advertising the old
    count: one unit left, two listings each saying more are available, and the
    second sale is an oversell. Each listing is updated AS its own seller — one
    account's token cannot touch the other's listing.

    True if every listing was updated; False if any failed, so a caller can
    tell "eBay is in step" from "eBay is partly in step"."""
    listings = [l for l in item.listings
                if l.platform == Platform.EBAY and l.status == ListingStatus.ACTIVE]
    if not listings:
        return False
    from app.routes.ebay import get_adapter
    pushed = failed = 0
    for listing in listings:
        try:
            # the listing's own account: another seller's token can't touch it
            adapter = get_adapter(listing.seller_account)
            if not adapter.auth.connected:
                failed += 1
                continue
            adapter.update_quantity(item.sku, item.remaining,
                                    offer_id=listing.offer_id or "",
                                    listing_id=listing.platform_listing_id or "")
            pushed += 1
            log_action(session, "ebay.quantity_sync", sku=item.sku, platform="ebay",
                       detail=f"availableQuantity -> {item.remaining} on "
                              f"{listing.platform_listing_id}"
                              + (f" ({listing.seller_account})"
                                 if listing.seller_account else ""))
        except Exception as exc:   # one account's failure must not skip the rest
            failed += 1
            log_action(session, "ebay.quantity_sync", sku=item.sku, platform="ebay",
                       result="error",
                       detail=f"{listing.platform_listing_id}: {str(exc)[:400]}")
            (notifier or get_notifier()).send(
                f"Couldn't sync eBay quantity for {item.sku} "
                f"({item.remaining} left) on listing "
                f"{listing.platform_listing_id}: {exc}")
    return pushed > 0 and failed == 0


def process_sale(
    session: Session,
    platform: Platform,
    listing_id: str,
    *,
    notifier: Notifier | None = None,
    ebay_delist=None,
) -> bool:
    """Handle a detected sale of `listing_id` on `platform`. Idempotent —
    returns False if the listing is already ended/sold or unknown. `ebay_delist`
    is a callable(ListingRef) used for the safe API cross-delist (injected so
    this module stays import-light and testable)."""
    notifier = notifier or get_notifier()
    listing = session.scalar(select(Listing).where(
        Listing.platform == platform,
        Listing.platform_listing_id == str(listing_id),
        Listing.status == ListingStatus.ACTIVE,
    ))
    if listing is None:
        return False
    item = session.get(Item, listing.item_id)
    if item is None:
        return False

    listing.status = ListingStatus.SOLD
    listing.ended_at = utcnow()
    item.sync_vinted_flags()   # nothing live on Vinted -> not hidden/in review
    item.quantity_sold += 1                             # lifetime record
    item.quantity = max(0, (item.quantity or 0) - 1)    # available stock -1
    log_action(session, "sale.detected", sku=item.sku, platform=platform.value,
               detail=f"listing {listing_id}; {item.remaining} left")
    ident = f"{item.custom_sku} / {item.sku}" if item.custom_sku else item.sku
    notifier.send(f"💰 SOLD on {platform.value}: {item.title} [{ident}] — "
                  f"£{item.price} · {item.remaining} left in stock.")

    if item.remaining == 0:
        if item.status != ItemStatus.SOLD:
            item.transition_to(ItemStatus.SOLD)
        _cross_delist(session, item, sold_on=platform, notifier=notifier,
                      ebay_delist=ebay_delist)
    else:
        # stock remains
        if platform == Platform.VINTED:
            item.needs_relist = True  # picked up by the auto-relist sweep
            notifier.send(f"Vinted is single-quantity — relist {item.sku} for "
                          f"the next unit ({item.remaining} left).")
            log_action(session, "sale.relist_needed", sku=item.sku, platform="vinted",
                       detail=f"{item.remaining} left")
            # eBay doesn't know about Vinted sales — push the new stock figure
            push_ebay_quantity(session, item, notifier=notifier)
        # An eBay sale decrements eBay's own availableQuantity — nothing to do.
    return True


def _cross_delist(session, item, sold_on: Platform, notifier: Notifier, ebay_delist):
    """End the item's other live listings now it's fully sold.

    Every one of them: the other platform, other Vinted accounts, and other
    eBay accounts. The same stock is listed on two eBay accounts for exposure,
    so a sale on one has to take the other down - including when the sale was
    itself on eBay. The sold listing is already marked SOLD by the caller, so
    it isn't in this sweep."""
    _flag_vinted_delists(session, item, sold_on, notifier)

    others = [l for l in item.listings
              if l.platform == Platform.EBAY and l.status == ListingStatus.ACTIVE]
    if not others:
        return
    if ebay_delist is None:
        notifier.send(f"Sold out on {sold_on.value} — end the eBay listing"
                      f"{'s' if len(others) > 1 else ''} for {item.sku}.")
        return

    from app.platforms.base import ListingRef
    from app.platforms.ebay import auth as ebay_auth

    connected = set(ebay_auth.stored_accounts())
    for listing in others:
        account = listing.seller_account or ""
        if account and connected and account not in connected:
            # a listing on an account this app has no token for
            log_action(session, "sale.cross_delist_needed", sku=item.sku,
                       platform="ebay",
                       detail=f"sold on {sold_on.value}; end listing "
                              f"{listing.platform_listing_id} by hand on {account}")
            notifier.send(
                f"SOLD on {sold_on.value} — end the eBay listing for {item.sku} "
                f"by hand: it's on {account}, which this app isn't connected to.")
            continue
        try:
            ebay_delist(ListingRef(
                platform=Platform.EBAY,
                listing_id=listing.platform_listing_id,
                offer_id=listing.offer_id,
            ), account)
            listing.status = ListingStatus.ENDED
            listing.ended_at = utcnow()
            log_action(session, "sale.cross_delist", sku=item.sku, platform="ebay",
                       detail=f"auto-ended {listing.platform_listing_id}"
                              + (f" on {account}" if account else "")
                              + f" after a {sold_on.value} sale")
            notifier.send(f"Auto-ended the eBay listing for {item.sku}"
                          + (f" on {account}" if account else "")
                          + f" (sold on {sold_on.value}).")
        except Exception as exc:
            log_action(session, "sale.cross_delist", sku=item.sku, platform="ebay",
                       result="error", detail=str(exc)[:500])
            notifier.send(f"Couldn't auto-end eBay for {item.sku}: {exc}. "
                          f"End it manually.")


def _flag_vinted_delists(session, item, sold_on: Platform, notifier: Notifier) -> None:
    """Queue a delist for each Vinted listing still up, one per account.

    Vinted has no API, so this drives the headed browser — hence a queued job
    rather than something done inline: the worker runs it in turn, at the usual
    pace, on the account the listing lives on. Until this existed the app only
    asked you to do it, and an item sold on eBay stayed live on Vinted."""
    from app.jobs import enqueue_in

    for listing in item.listings:
        if listing.platform != Platform.VINTED or listing.status != ListingStatus.ACTIVE:
            continue
        account = listing.account.label if listing.account is not None else "Vinted"
        # queued on THIS session: we're inside the sale's transaction, and a
        # second session would wait on a writer that can't finish until we do
        queued = enqueue_in(session, item.id, "vinted-delist", listing.account_id)
        log_action(session, "sale.cross_delist_needed", sku=item.sku, platform="vinted",
                   detail=f"sold on {sold_on.value}; "
                          + (f"delist queued for {account}" if queued
                             else f"delist already queued for {account}"))
        notifier.send(
            f"SOLD on {sold_on.value} — delisting {item.sku} on Vinted "
            f"[{account}]: queued, the browser opens when the queue reaches it."
            if queued else
            f"SOLD on {sold_on.value} — a Vinted delist for {item.sku} "
            f"[{account}] is already queued.")


def _stock_for(adapter, offer_id: str, seller: str):
    """offer_stock() from the account that owns the offer.

    `adapter` is the caller's (the default seller). For a listing on another
    account, build that account's adapter - injected callers in tests just get
    the one they passed."""
    if not seller:
        return adapter.offer_stock(offer_id)
    try:
        from app.routes.ebay import get_adapter
        return get_adapter(seller).offer_stock(offer_id)
    except Exception:
        return adapter.offer_stock(offer_id)


def _apply_sold_total(session: Session, listing, item, total_sold: int,
                      notifier: Notifier, baseline_note: str) -> int:
    """Apply a listing's cumulative sold count. Returns units newly applied.

    First sight is adopted as a baseline, never read as new sales: eBay's
    figure is a LIFETIME one and may already count sales from a previous
    listing of the same stock."""
    if listing.sold_units is None:
        listing.sold_units = total_sold
        log_action(session, "sale.baseline", sku=item.sku, platform="ebay",
                   detail=baseline_note)
        return 0

    delta = total_sold - (listing.sold_units or 0)
    if delta <= 0:
        return 0

    item.quantity_sold += delta                              # lifetime record
    item.quantity = max(0, (item.quantity or 0) - delta)     # available stock -delta
    listing.sold_units = total_sold
    log_action(session, "sale.detected", sku=item.sku, platform="ebay",
               detail=f"eBay soldQuantity {total_sold} (+{delta}); "
                      f"{item.remaining} left")
    ident = f"{item.custom_sku} / {item.sku}" if item.custom_sku else item.sku
    notifier.send(f"💰 SOLD on eBay: {item.title} [{ident}] — "
                  f"{delta} unit(s) · {item.remaining} left in stock.")
    return delta


def _sold_out(session: Session, listing, item, notifier: Notifier,
              ebay_delist=None) -> None:
    """Close the item down once nothing is left, wherever it sold.

    `ebay_delist` ends the item's OTHER eBay listings for real. Without it the
    cross-delist only sends a message: the same stock is listed on two eBay
    accounts for exposure, and a copy left live after the sale is an oversell
    waiting to happen."""
    if item.remaining > 0:
        return
    if listing.status == ListingStatus.ACTIVE:
        # Only the listing that actually took the money is SOLD. A twin on the
        # other account that simply has to come down is ENDED — calling it sold
        # invents a sale that never happened, and the figures are read.
        listing.status = (ListingStatus.SOLD if (listing.sold_units or 0) > 0
                          else ListingStatus.ENDED)
        listing.ended_at = utcnow()
    if item.status != ItemStatus.SOLD:
        item.transition_to(ItemStatus.SOLD)
        _cross_delist(session, item, sold_on=Platform.EBAY,
                      notifier=notifier, ebay_delist=ebay_delist)


def reconcile_ebay_orders(session: Session, adapter,
                          notifier: Notifier | None = None,
                          ebay_delist=None) -> int:
    """Detect sales on eBay listings that have NO offer id.

    Those are listings made by hand on eBay and linked here — nearly half of
    the live ones — and the offer-based poll skips them entirely, so their
    sales went unseen: stock stayed overstated and the other platforms were
    never cross-delisted.

    eBay's orders carry the listing id whatever created the listing, so one
    call per account covers them all. Per-listing Trading GetItem would also
    work and is the wrong tool: dozens of calls a poll is the Trading quota
    drain that was deliberately removed."""
    notifier = notifier or get_notifier()
    listings = [l for l in session.scalars(select(Listing).where(
        Listing.platform == Platform.EBAY,
        Listing.status.in_((ListingStatus.ACTIVE, ListingStatus.SOLD)),
    )) if not l.offer_id and l.platform_listing_id]
    if not listings:
        return 0

    # Oldest listing decides how far back to ask: a sale can predate the last
    # poll by a long way when nothing has been polling these at all.
    by_account: dict[str, list] = {}
    for listing in listings:
        by_account.setdefault(listing.seller_account or "", []).append(listing)

    applied = 0
    for account, account_listings in by_account.items():
        since = min((l.created_at for l in account_listings if l.created_at),
                    default=None)
        try:
            account_adapter = adapter
            if account:
                from app.routes.ebay import get_adapter
                account_adapter = get_adapter(account)
            events = account_adapter.check_sales(since)
        except Exception as exc:                  # one account must not stop the rest
            log_action(session, "sale.orders_poll", platform="ebay", result="error",
                       detail=f"{account or 'default'}: {str(exc)[:200]}")
            continue

        # Units per listing across every order, so the total is comparable with
        # the cumulative count the offer path keeps.
        units: dict[str, int] = {}
        for event in events:
            if event.listing_id:
                units[str(event.listing_id)] = (units.get(str(event.listing_id), 0)
                                                + max(1, getattr(event, "quantity", 1)))

        for listing in account_listings:
            total = units.get(str(listing.platform_listing_id), 0)
            item = session.get(Item, listing.item_id)
            if item is None:
                continue
            applied += _apply_sold_total(
                session, listing, item, total, notifier,
                baseline_note=f"listing {listing.platform_listing_id} starts at "
                              f"{total} sold from orders (not counted as new sales)")
            _sold_out(session, listing, item, notifier, ebay_delist)
    return applied


def reconcile_ebay_sales(session: Session, adapter, notifier: Notifier | None = None,
                         ebay_delist=None) -> int:
    """Reconcile eBay sales by the listing's authoritative soldQuantity, so a
    multi-quantity eBay listing is tracked unit-by-unit. Fixes the oversell bug
    where the first eBay sale marked the whole listing sold and later units went
    undetected. For each tracked eBay listing with an offer, applies the newly
    sold units to stock, ends the listing when eBay is out of stock, and (on
    sell-out) flags the Vinted side for manual delisting. Returns units applied.
    """
    notifier = notifier or get_notifier()
    # every eBay listing we still consider live enough to have unsold units
    pairs = [(l.id, l.offer_id, l.seller_account or "")
             for l in session.scalars(select(Listing).where(
                 Listing.platform == Platform.EBAY,
                 Listing.status.in_((ListingStatus.ACTIVE, ListingStatus.SOLD)),
             )) if l.offer_id]

    applied = 0
    for listing_pk, offer_id, seller in pairs:
        # ask the account that owns the listing: another seller's token gets
        # a 404, which offer_stock() swallows, so its sales went undetected
        stock = _stock_for(adapter, offer_id, seller)
        if not stock:
            continue
        listing = session.get(Listing, listing_pk)
        if listing is None:
            continue
        item = session.get(Item, listing.item_id)
        if item is None:
            continue

        applied += _apply_sold_total(
            session, listing, item, stock["sold"], notifier,
            baseline_note=f"offer {offer_id} starts at soldQuantity "
                          f"{stock['sold']} (not counted as new sales)")

        out_of_stock = stock["available"] <= 0 or "OUT_OF_STOCK" in stock["status"] \
            or "COMPLETED" in stock["status"] or "ENDED" in stock["status"]
        if item.remaining <= 0:
            _sold_out(session, listing, item, notifier, ebay_delist)  # sold everywhere
        elif out_of_stock and listing.status == ListingStatus.ACTIVE:
            # eBay's own stock ran out but the app still has units — the app's
            # quantity sync keeps eBay stock in step, so this means a mismatch;
            # end the eBay listing so it stops selling and flag it.
            listing.status = ListingStatus.ENDED
            listing.ended_at = utcnow()
            log_action(session, "ebay.out_of_stock", sku=item.sku, platform="ebay",
                       detail=f"eBay OUT_OF_STOCK but {item.remaining} left locally")
    return applied
