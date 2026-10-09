"""Vinted routes. Browser tasks run in background threads (they involve a live
browser window and human interaction), report into the activity log, and the
/vinted page shows the latest status."""
import threading
from datetime import timezone
from decimal import Decimal
from urllib.parse import quote

import re

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import paths
from app.accounts import (
    AccountError,
    AccountRef,
    account_id_for_item,
    add_account,
    all_accounts,
    default_ref,
    get_ref,
    remove_account,
    set_default,
    update_account,
)
from app.db import get_session, session_scope
from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    NOT_LIVE,
    Platform,
    VintedAccount,
    log_action,
    utcnow,
)
from app.notifier import get_notifier
from app.platforms.vinted.session import VintedPaused, profile_dir
from app.platforms.vinted.util import RateLimited
from app.templating import templates

router = APIRouter()


class NoVintedAccount(Exception):
    """Something asked for a Vinted browser while no account is configured."""

# Latest background-task status: one line for the page as a whole, plus one per
# Vinted account so each account's card shows what ITS browser last did.
_state_lock = threading.Lock()
_state = {"task": "", "message": "No Vinted task run yet this session."}
_account_states: dict[int, dict] = {}


def _set_state(task: str, message: str, account_id: int | None = None) -> None:
    with _state_lock:
        _state["task"] = task
        _state["message"] = message
        if account_id:
            _account_states[account_id] = {"task": task, "message": message}


def _account_state(account_id: int) -> dict:
    with _state_lock:
        return dict(_account_states.get(
            account_id, {"task": "", "message": "No task run yet this session."}))


def _spawn(task: str, target, account_id: int | None = None) -> None:
    def runner():
        try:
            target()
        except Exception as exc:  # background thread: report, never crash the app
            _set_state(task, f"{task} failed: {exc}", account_id)
            with session_scope() as s:
                log_action(s, f"vinted.{task}", platform="vinted",
                           result="error", detail=str(exc)[:1000])
            get_notifier().send(f"Vinted {task} failed: {exc}")

    threading.Thread(target=runner, daemon=True, name=f"vinted-{task}").start()


def _adapter(account: AccountRef | None = None, allow_paused: bool = False):
    """An adapter bound to one account's browser profile.

    Refuses when there's no account at all (you removed them): opening the
    legacy config.yaml profile then would drive whichever login it happens to
    hold — exactly the mix-up accounts exist to prevent.

    `allow_paused` is for the two things a human does by hand — opening the
    window and logging in. Pause means the app stops acting on its own; it was
    never meant to lock you out of your own account, and a paused account is
    exactly the one you need to get into (to log back in, or to withdraw a
    balance out of a blocked login)."""
    if account is None:
        raise NoVintedAccount(
            "No Vinted account set up — add one on the Accounts page, then log "
            "in to it once.")
    if not account.enabled and not allow_paused:
        # Every Vinted action goes through here, so one check covers the
        # scheduled sweeps, the job queue and the buttons alike.
        raise VintedPaused(
            f"{account.label} is paused — nothing will run on that account "
            f"until you turn it back on from the Accounts page.")
    from app.platforms.vinted.adapter import VintedAdapter
    return VintedAdapter(account)


# Flags that mean "this listing came down and has to be written up again
# somewhere else". A draft IS that work being done, so it clears them. A
# takedown for any other reason (a counterfeit flag, say) is left alone - that
# isn't something drafting a listing answers.
_RELIST_FLAG = "relist on another account"


def _record_vinted_draft(session, item, account_id: int | None) -> None:
    """Note the draft against the item, and catch the item up with it.

    Called wherever a Vinted draft is saved. Adding the marker lets a later
    import link the listing once you publish it from Vinted > Drafts; clearing
    the warning and moving the item out of 'delisted' is what stops the
    inventory still asking for work you've just done."""
    from app.models import ItemStatus, Listing, ListingStatus, Platform

    if not any(l.platform == Platform.VINTED and l.status == ListingStatus.DRAFT
               and l.account_id == account_id for l in item.listings):
        # appended through the relationship, not session.add(item_id=...): the
        # in-memory item then carries the marker straight away, so the guard
        # above sees it and a second call in the same session can't duplicate it
        item.listings.append(Listing(platform=Platform.VINTED,
                                     account_id=account_id,
                                     platform_listing_id="",
                                     status=ListingStatus.DRAFT))
    if _RELIST_FLAG in (item.takedown_reason or ""):
        item.takedown_reason = ""
    if item.status in (ItemStatus.UNLISTED, ItemStatus.DELISTED):
        item.transition_to(ItemStatus.DRAFT)


def _resolve_account(item_id: int) -> AccountRef | None:
    """The account an item's Vinted actions belong on (live listing > last
    listing > default)."""
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return default_ref(s)
        return get_ref(s, account_id_for_item(s, item))


def _ref(account_id: int | None) -> AccountRef | None:
    with session_scope() as s:
        return get_ref(s, account_id)


def profile_exists(profile: str = "") -> bool:
    d = profile_dir(profile)
    return any(d.iterdir())


# ---------- connect-accounts page ----------

@router.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, session: Session = Depends(get_session)):
    """Combined eBay + Vinted connection page. Vinted can hold several accounts;
    each row is one login with its own browser session."""
    from app.config import ebay_settings
    from app.platforms.ebay import auth as ebay_auth
    from app.platforms.ebay.auth import EbayAuth
    active = session.scalars(select(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.status == ListingStatus.ACTIVE,
    )).all()
    counts: dict[int | None, int] = {}
    for listing in active:
        counts[listing.account_id] = counts.get(listing.account_id, 0) + 1
    accounts = []
    for account in all_accounts(session):
        accounts.append({
            "account": account,
            "logged_in": profile_exists(account.profile_dir),
            "active_count": counts.get(account.id, 0),
            "state": _account_state(account.id),
        })
    with _state_lock:
        state = dict(_state)
    settings = ebay_settings()
    exports = sorted((p.name for p in paths.exports_dir().glob("*.csv")),
                     reverse=True)[:8]
    ebay_default = ebay_auth.default_account()
    ebay_counts: dict[str, int] = {}
    for listing in session.scalars(select(Listing).where(
            Listing.platform == Platform.EBAY,
            Listing.status == ListingStatus.ACTIVE)).all():
        key = listing.seller_account or ""
        ebay_counts[key] = ebay_counts.get(key, 0) + 1

    return templates.TemplateResponse(request, "accounts.html", {
        "exports": exports,
        "ebay_settings": settings,
        "ebay_connected": EbayAuth(settings).connected,
        "ebay_accounts": [{"name": name,
                           "is_default": name == ebay_default,
                           "live": ebay_counts.get(name, 0)}
                          for name in ebay_auth.stored_accounts()],
        "ebay_untagged": ebay_counts.get("", 0),
        "accounts": accounts,
        "unassigned_count": counts.get(None, 0),
        "has_profile": any(a["logged_in"] for a in accounts),
        "state": state,
        "active_count": len(active),
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


# ---------- manage Vinted accounts ----------

def _accounts_redirect(msg: str = "", error: str = ""):
    q = f"?msg={quote(msg)}" if msg else (f"?error={quote(error)}" if error else "")
    return RedirectResponse("/accounts" + q, status_code=303)


@router.post("/accounts/vinted/add")
def vinted_account_add(label: str = Form(""), profile_url: str = Form("")):
    """Add a Vinted login. It starts logged-out with a brand-new browser profile
    of its own — open its login browser and sign in there once."""
    with session_scope() as s:
        try:
            account = add_account(s, label, profile_url)
        except AccountError as exc:
            return _accounts_redirect(error=str(exc))
        name, profile = account.label, account.profile_dir
        log_action(s, "vinted.account_add", platform="vinted",
                   detail=f"{name} (profile {profile})")
    return _accounts_redirect(
        f"Added “{name}” — open its login browser and sign in to that account. "
        f"Its session is stored separately in data/{profile}.")


@router.post("/accounts/vinted/{account_id}/update")
def vinted_account_update(account_id: int, label: str = Form(""),
                          profile_url: str = Form(""), enabled: str = Form("")):
    with session_scope() as s:
        try:
            account = update_account(s, account_id, label=label,
                                     profile_url=profile_url,
                                     enabled=bool(enabled))
        except AccountError as exc:
            return _accounts_redirect(error=str(exc))
        name = account.label
        log_action(s, "vinted.account_update", platform="vinted", detail=name)
    return _accounts_redirect(f"Saved “{name}”.")


@router.post("/accounts/vinted/{account_id}/payments")
def vinted_export_payments(account_id: int):
    """One account's payment history, on its own."""
    account = _ref(account_id)
    if account is None:
        return _accounts_redirect(error="Account not found.")
    return _start_export([account], want_sales=False,
                         what="payment history")


@router.post("/accounts/vinted/export")
async def vinted_export_records(request: Request):
    """Payments AND sold orders for the chosen accounts, in one spreadsheet."""
    form = await request.form()
    ids = [int(x) for x in form.getlist("account_ids") if str(x).isdigit()]
    kinds = form.getlist("kind") or ["payments", "sales"]
    accounts = [a for a in (_ref(i) for i in ids) if a is not None]
    if not accounts:
        return _accounts_redirect(error="Pick at least one account to export.")
    return _start_export(accounts,
                         want_payments="payments" in kinds,
                         want_sales="sales" in kinds,
                         what=" + ".join(kinds))


def _start_export(accounts, want_payments: bool = True, want_sales: bool = True,
                  what: str = "history"):
    """Run the export for each account in turn and write ONE csv.

    Read-only, and deliberately allowed on a PAUSED account: pause stops the app
    acting on its own, and this is you asking for a statement out of an account
    you otherwise don't want touched. It lists nothing, edits nothing, deletes
    nothing — so it doesn't go through the adapter that enforces the pause.

    One account at a time, because one browser runs at a time."""
    from app import vinted_payments

    labels = ", ".join(a.label for a in accounts)
    first_id = accounts[0].id

    def task():
        import time as _time

        from app.platforms.vinted.session import VintedBusy

        rows: list[dict] = []
        for account in accounts:
            _set_state("export", f"{account.label}: opening…", account.id)
            for attempt in range(6):
                try:
                    rows.extend(vinted_payments.fetch_account_records(
                        account,
                        progress=lambda m, a=account: _set_state(
                            "export", f"{a.label}: {m}", a.id),
                        want_payments=want_payments, want_sales=want_sales))
                    break
                except VintedBusy:
                    # one browser at a time: wait for whatever has it rather
                    # than dropping this account out of the spreadsheet
                    _set_state("export",
                               f"{account.label}: browser busy, waiting…", account.id)
                    _time.sleep(20)
                except Exception as exc:  # one account mustn't lose the rest
                    _set_state("export", f"{account.label}: failed — {exc}",
                               account.id)
                    get_notifier().send(
                        f"Vinted export failed for {account.label}: {exc}")
                    break
            else:
                _set_state("export",
                           f"{account.label}: skipped — the browser stayed busy",
                           account.id)
                get_notifier().send(
                    f"Vinted export skipped {account.label}: the browser was in "
                    f"use throughout.")

        name = vinted_payments.export_filename(
            "-".join(a.label for a in accounts) if len(accounts) < 3 else "all-accounts")
        path = paths.exports_dir() / name
        path.write_text(vinted_payments.to_csv(rows), encoding="utf-8-sig")
        promo = vinted_payments.promo_line(rows)
        by_account = {}
        for row in rows:
            by_account[row.get("account", "?")] = by_account.get(row.get("account", "?"), 0) + 1
        summary = ", ".join(f"{k}: {v}" for k, v in by_account.items()) or "nothing found"
        message = (f"{len(rows)} row(s) saved to {name} ({summary}) \u2014 {promo}")
        _set_state("export", message, first_id)
        with session_scope() as s:
            log_action(s, "vinted.records_export", platform="vinted",
                       detail=f"{labels}: {message}")
        get_notifier().send(f"Vinted export: {message}")

    _spawn("export", task, first_id)
    return _accounts_redirect(
        f"Exporting {what} for {labels} — a browser window opens for each in "
        f"turn; log in there if it asks. The CSV lands in data/exports and "
        f"appears on this page when it's done.")


@router.get("/accounts/vinted/exports/{name}")
def download_export(name: str):
    """Hand back a generated export. The name is matched against what's on
    disk rather than joined into a path, so nothing outside data/exports can be
    read through this."""
    from fastapi.responses import FileResponse

    folder = paths.exports_dir()
    match = next((p for p in folder.glob("*.csv") if p.name == name), None)
    if match is None:
        raise HTTPException(status_code=404, detail="Export not found")
    return FileResponse(match, media_type="text/csv", filename=match.name)


@router.post("/accounts/vinted/{account_id}/pause")
def vinted_account_pause(account_id: int, resume: str = Form("")):
    """Stop (or restart) everything on one account.

    Paused means paused: the scheduled import and auto-relist skip it, queued
    jobs for it stay queued instead of running, and any button that would open
    its browser refuses. Its listings stay live on Vinted and its items stay in
    the inventory — this is about what the app does, not what's for sale."""
    with session_scope() as s:
        try:
            account = update_account(s, account_id, enabled=bool(resume))
        except AccountError as exc:
            return _accounts_redirect(error=str(exc))
        name = account.label
        log_action(s, "vinted.account_pause", platform="vinted",
                   detail=f"{name}: {'resumed' if resume else 'paused'}")
        held = 0
        if not resume:
            from app.models import Job
            held = len(s.scalars(select(Job).where(
                Job.status == "queued", Job.account_id == account_id,
                Job.action.like("vinted%"))).all())
    if resume:
        return _accounts_redirect(f"“{name}” resumed — scheduled sweeps and any "
                                  f"queued jobs will run again.")
    return _accounts_redirect(
        f"“{name}” paused — nothing will run on it until you resume."
        + (f" {held} queued job(s) are held, not cancelled." if held else ""))


@router.post("/accounts/vinted/{account_id}/default")
def vinted_account_default(account_id: int):
    with session_scope() as s:
        try:
            account = set_default(s, account_id)
        except AccountError as exc:
            return _accounts_redirect(error=str(exc))
        name = account.label
    return _accounts_redirect(f"New listings will go to “{name}” by default.")


@router.post("/accounts/vinted/{account_id}/remove")
def vinted_account_remove(account_id: int, wipe: str = Form(""),
                          end_listings: str = Form("")):
    """Remove an account. Its items and listings stay in the inventory (they
    just stop being tagged to a login); tick 'end_listings' to also mark its
    still-live listings ended locally, and 'wipe' to delete the saved browser
    session from disk."""
    with session_scope() as s:
        try:
            name = remove_account(s, account_id, wipe_profile=bool(wipe),
                                  end_listings=bool(end_listings))
        except AccountError as exc:
            return _accounts_redirect(error=str(exc))
        log_action(s, "vinted.account_remove", platform="vinted",
                   detail=f"{name}"
                          + (" (live listings ended locally)" if end_listings else "")
                          + (" (browser session wiped)" if wipe else ""))
    with _state_lock:
        _account_states.pop(account_id, None)
    return _accounts_redirect(
        f"Removed “{name}”. Its items are still in the inventory"
        + (", and its live listings are marked ended locally" if end_listings else "")
        + (". Its saved browser session was deleted." if wipe
           else "; the saved browser session was left on disk."))


# old per-platform pages now redirect into the combined page (keeping any
# ?msg=/?error= from the connect/import POST redirects)
@router.get("/vinted", response_class=HTMLResponse)
def vinted_page(request: Request):
    q = request.url.query
    return RedirectResponse("/accounts" + (f"?{q}" if q else ""), status_code=307)


@router.post("/vinted/login")
def vinted_login(account_id: int = Form(0)):
    account = _ref(account_id)
    aid = account.id if account else None

    def task():
        _set_state("login", "Browser open — log in to Vinted, then close the window.", aid)
        ok = _adapter(account, allow_paused=True).login_flow()
        _set_state("login", "Already logged in — session looks good." if ok else
                   "Login window closed. Session saved if you logged in; "
                   "it's verified on the next action.", aid)
        with session_scope() as s:
            log_action(s, "vinted.login_flow", platform="vinted",
                       detail=account.label if account else "")

    _spawn("login", task, aid)
    return RedirectResponse(
        "/vinted?msg=" + quote(
            f"Opening a browser window for “{account.label if account else 'Vinted'}” — "
            f"log in there, then close it."),
        status_code=303,
    )


@router.post("/vinted/open")
def vinted_open(account_id: int = Form(0)):
    account = _ref(account_id)
    aid = account.id if account else None

    paused = account is not None and not account.enabled

    def task():
        label = account.label if account else ""
        # Logged on the way IN as well as out: without this the only record of
        # a browser session is the moment it ended, which makes "why did it
        # close?" impossible to answer.
        with session_scope() as s:
            log_action(s, "vinted.browser_opened", platform="vinted", detail=label)
        _set_state("open", "Browser open — use Vinted, then close the window. "
                   "It stays open until you do."
                   + (" The account stays paused; nothing runs on it by itself."
                      if paused else ""), aid)
        ok = _adapter(account, allow_paused=True).open_browser()
        _set_state("open", "Browser closed. " + (
            "Session was logged in ✓" if ok else "Was not logged in."), aid)
        with session_scope() as s:
            log_action(s, "vinted.open_browser", platform="vinted", detail=label)

    _spawn("open", task, aid)
    return RedirectResponse(
        "/vinted?msg=" + quote(
            f"Opening “{account.label if account else 'Vinted'}” in a browser window…"),
        status_code=303,
    )


@router.post("/vinted/verify")
def vinted_verify(account_id: int = Form(0)):
    account = _ref(account_id)
    aid = account.id if account else None

    def task():
        _set_state("verify", "Checking Vinted session in a browser window…", aid)
        try:
            ok = _adapter(account).verify_session()
        except RateLimited as exc:
            _set_state("verify", str(exc), aid)
            return
        _set_state("verify", "Logged in ✓" if ok else
                   "NOT logged in — run the login flow.", aid)
        with session_scope() as s:
            log_action(s, "vinted.verify", platform="vinted",
                       detail=f"{account.label if account else ''}: "
                              + ("logged in" if ok else "logged out"))

    _spawn("verify", task, aid)
    return RedirectResponse("/vinted?msg=" + quote("Verifying session…"), status_code=303)


# ---------- sold check ----------

@router.post("/vinted/check-sales")
def vinted_check_sales(account_id: int = Form(0)):
    account = _ref(account_id)
    aid = account.id if account else None

    def task():
        with session_scope() as s:
            listings = s.scalars(
                select(Listing).where(
                    Listing.platform == Platform.VINTED,
                    Listing.status == ListingStatus.ACTIVE,
                    Listing.account_id == aid,
                )
            ).all()
            pairs = [(l.platform_listing_id, l.url) for l in listings]
        if not pairs:
            _set_state("sold-check", "No active Vinted listings to check.", aid)
            return

        _set_state("sold-check", f"Checking {len(pairs)} Vinted listing(s)…", aid)
        events = _adapter(account).check_listings_sold(pairs)

        # One route for a detected sale: process_sale decrements stock, decides
        # whether the item is actually sold out, ends the item's other listings
        # (other platform, other accounts) and pushes the new quantity to eBay.
        # Doing it by hand here left items marked SOLD with stock remaining and
        # their eBay listing still live.
        from app.sales import process_sale

        with session_scope() as s:
            for event in events:
                process_sale(s, Platform.VINTED, event.listing_id,
                             ebay_delist=_ebay_delist_any_account())
            log_action(s, "vinted.sold_check", platform="vinted",
                       detail=f"{len(pairs)} checked, {len(events)} sold")
        _set_state("sold-check",
                   f"Done: {len(pairs)} checked, {len(events)} newly sold.", aid)

    _spawn("sold-check", task, aid)
    return RedirectResponse(
        "/vinted?msg=" + quote("Sold-check running — watch the browser window."),
        status_code=303,
    )


def _apply_listing_ages(ages: dict) -> int:
    """Set listed_at from the age Vinted reports for each listing. Returns how
    many items were corrected.

    Our own listed_at is only "when the app first saw it", so an imported
    wardrobe shows every item as listed today. Vinted knows when it actually
    went up ("3 weeks ago"), and apply_listing_age keeps whichever is more
    precise."""
    if not ages:
        return 0
    from app import vinted_import
    changed = 0
    with session_scope() as s:
        for listing_id, age in ages.items():
            listing = s.scalar(select(Listing).where(
                Listing.platform == Platform.VINTED,
                Listing.platform_listing_id == str(listing_id),
            ))
            item = s.get(Item, listing.item_id) if listing else None
            if item is not None and vinted_import.apply_listing_age(s, item, age):
                changed += 1
    return changed


@router.post("/vinted/check-sales-fast")
def vinted_check_sales_fast():
    """Browserless sold-check: fetches each item page over plain HTTP (no login,
    no browser window). Much faster than the browser check; the tradeoff is
    possible IP rate-limiting, which we pace for and treat as 'unknown'."""
    import random
    import time as _time
    from app import vinted_import

    def task():
        with session_scope() as s:
            listings = s.scalars(select(Listing).where(
                Listing.platform == Platform.VINTED,
                Listing.status == ListingStatus.ACTIVE,
            )).all()
            pairs = [(l.platform_listing_id, l.url) for l in listings if l.url]
        if not pairs:
            _set_state("quick-check", "No active Vinted listings to check.")
            return

        sold_ids, in_progress_ids, unknown = [], [], 0
        ages: dict[str, tuple] = {}
        for i, (lid, url) in enumerate(pairs, 1):
            _set_state("quick-check", f"Quick check: {i}/{len(pairs)}…")
            # one fetch answers both "has it sold?" and "how long has it been up?"
            result = vinted_import.check_item_http(url)
            status = result["status"]
            if result["age"]:
                ages[lid] = result["age"]
            if status == "sold":
                sold_ids.append(lid)
            elif status == "in_progress":
                in_progress_ids.append(lid)
            elif status == "unknown":
                unknown += 1
            if i < len(pairs):
                _time.sleep(random.uniform(1.5, 3.5))  # pace to avoid IP throttle

        redated = _apply_listing_ages(ages)

        # same handling as the scheduler: decrement stock + auto-end eBay
        from app.sales import process_sale
        ebay_delist = None
        try:
            from app.routes.ebay import get_adapter
            adapter = get_adapter()
            if adapter.auth.connected:
                ebay_delist = _ebay_delist_any_account()
        except Exception:
            pass

        with session_scope() as s:
            for lid in sold_ids:
                process_sale(s, Platform.VINTED, lid, ebay_delist=ebay_delist)
            for lid in in_progress_ids:
                listing = s.scalar(select(Listing).where(
                    Listing.platform == Platform.VINTED,
                    Listing.platform_listing_id == lid,
                ))
                item = s.get(Item, listing.item_id) if listing else None
                if item:
                    get_notifier().send(
                        f"Vinted CHECK IN PROGRESS: {item.title} ({item.sku}) — "
                        f"a sale is pending review, don't relist/cross-list yet.")
            log_action(s, "vinted.sold_check_fast", platform="vinted",
                       detail=f"{len(pairs)} checked, {len(sold_ids)} sold, "
                              f"{len(in_progress_ids)} in-progress, {unknown} unknown, "
                              f"{redated} days-listed corrected")
        if sold_ids:
            auto_relist_pending()  # republish any multi-qty item with stock left
        parts = [f"{len(sold_ids)} newly sold"]
        if redated:
            parts.append(f"{redated} days-listed corrected from Vinted")
        if in_progress_ids:
            parts.append(f"{len(in_progress_ids)} check-in-progress (sale pending)")
        if unknown:
            parts.append(f"{unknown} unreadable")
        _set_state("quick-check",
                   f"Quick check done: {len(pairs)} checked — " + ", ".join(parts) + ".")

    _spawn("quick-check", task)
    return RedirectResponse(
        "/vinted?msg=" + quote("Quick sold-check running (no browser) — "
                               "refresh for progress."),
        status_code=303,
    )


# ---------- wardrobe import + items page ----------

def run_wardrobe_import(account: AccountRef | None = None) -> None:
    """One full wardrobe import for ONE account (blocking). Shared by the
    /vinted/import route (spawned in a thread) and the scheduler's auto-import.
    Only that account's listings are touched — reconciling deletions against
    another account's wardrobe would wrongly end its live listings."""
    from app import vinted_import
    if account is None:
        account = _ref(0)
    aid = account.id if account else None
    label = account.label if account else "Vinted"
    _set_state("import", f"Importing the {label} wardrobe — browser open…", aid)
    # Listing ids we already have good data for — skip re-fetching their
    # pages so we don't rate-limit before reaching new/thin items.
    from app.vinted_import import _looks_like_import_blob
    skip = set()
    with session_scope() as s:
        for l in s.scalars(select(Listing).where(
                Listing.platform == Platform.VINTED,
                Listing.account_id == aid)).all():
            item = s.get(Item, l.item_id)
            if item and item.photos and not _looks_like_import_blob(item.title):
                skip.add(str(l.platform_listing_id))
    raw, note = _adapter(account).import_wardrobe(
        progress=lambda m: _set_state("import", f"Import: {m}", aid),
        skip_details_for=skip,
    )
    _set_state("import", f"Import: saving {len(raw)} items and downloading photos…", aid)
    ebay_delist = None
    try:
        from app.routes.ebay import get_adapter
        adapter = get_adapter()
        if adapter.auth.connected:
            ebay_delist = adapter.delist
    except Exception:
        pass
    with session_scope() as s:
        stats = vinted_import.sync_wardrobe(s, raw, ebay_delist=ebay_delist,
                                            account_id=aid)
        log_action(s, "vinted.import", platform="vinted",
                   detail=f"{label}: {len(raw)} scraped: {stats}")
    msg = (f"Import done [{label}]: {len(raw)} found on Vinted — {stats['imported']} new, "
           f"{stats['marked_sold']} newly sold, {stats['repaired']} repaired, "
           f"{stats['updated']} already known"
           + (f", {stats['removed']} removed (deleted on Vinted)"
              if stats.get("removed") else "") + ".")
    if stats["photo_failures"]:
        msg += f" ({stats['photo_failures']} photos failed to download.)"
    if note:
        msg += f" NOTE: {note}"
    _set_state("import", msg, aid)
    get_notifier().send(msg)
    from app.accounts import touch
    touch(aid)


@router.post("/vinted/import")
def vinted_import_wardrobe(account_id: int = Form(0)):
    account = _ref(account_id)
    aid = account.id if account else None
    _spawn("import", lambda: run_wardrobe_import(account), aid)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(
            f"Import running for “{account.label if account else 'Vinted'}” — watch "
            f"the browser window, then refresh this page."),
        status_code=303,
    )


@router.get("/vinted/items", response_class=HTMLResponse)
def vinted_items(
    request: Request,
    session: Session = Depends(get_session),
    q: str = "",
    status: str = "",
    sort: str = "newest",
):
    from app.routes.items import SORTS, SORT_OPTIONS, item_matches

    listings = session.scalars(
        select(Listing).where(Listing.platform == Platform.VINTED)
        .order_by(Listing.created_at.desc())
    ).all()
    # one row per item; prefer its active listing, else the most recent
    by_item: dict[int, Listing] = {}
    for listing in listings:
        current = by_item.get(listing.item_id)
        if current is None or (current.status != ListingStatus.ACTIVE
                               and listing.status == ListingStatus.ACTIVE):
            by_item[listing.item_id] = listing
    rows = []
    for item_id, listing in by_item.items():
        item = session.get(Item, item_id)
        if item is None:
            continue
        has_active_ebay = any(
            l.platform == Platform.EBAY and l.status == ListingStatus.ACTIVE
            for l in item.listings
        )
        rows.append({"item": item, "listing": listing, "has_active_ebay": has_active_ebay})

    total = len(rows)
    if q.strip():
        rows = [r for r in rows if item_matches(r["item"], q)]
    # filter by the Vinted listing status shown on the card
    listing_statuses = {s.value for s in ListingStatus}
    if status in listing_statuses:
        rows = [r for r in rows if r["listing"].status.value == status]

    sort = sort if sort in SORTS else "newest"
    rows.sort(key=lambda r: SORTS[sort](r["item"]))

    with _state_lock:
        state = dict(_state)
    relist_pending = sum(
        1 for r in rows
        if r["item"].needs_relist and r["item"].remaining > 0
        and _active_vinted_listing(r["item"]) is None
    )
    return templates.TemplateResponse(request, "vinted_items.html", {
        "rows": rows,
        "state": state,
        "relist_pending": relist_pending,
        "q": q,
        "status": status,
        "sort": sort,
        "shown": len(rows),
        "total": total,
        "statuses": sorted(listing_statuses),
        "sort_options": SORT_OPTIONS,
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


def _latest_vinted_url(item: Item) -> str:
    vinted = [l for l in item.listings if l.platform == Platform.VINTED and l.url]
    if not vinted:
        return ""
    return sorted(vinted, key=lambda l: l.id)[-1].url


def _ensure_details(item_id: int) -> None:
    """Fetch description + full photos from the item's Vinted page if we only
    have the imported grid thumbnail."""
    from app import vinted_import
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return
        url = _latest_vinted_url(item)
        needs = vinted_import.needs_details(item)
    if not (needs and url):
        return
    details = _adapter(_resolve_account(item_id)).fetch_item_details(url)
    with session_scope() as s:
        item = s.get(Item, item_id)
        vinted_import.apply_item_details(s, item, details)


# ---- reusable per-item cores (shared by single-item routes and batch) ----

def _refresh_item_core(item_id: int) -> str:
    from app import vinted_import
    with session_scope() as s:
        item = s.get(Item, item_id)
        sku = item.sku if item else "?"
        url = _latest_vinted_url(item) if item else ""
    if not url:
        return f"{sku}: no Vinted URL"
    details = _adapter(_resolve_account(item_id)).fetch_item_details(url)
    with session_scope() as s:
        fresh = s.get(Item, item_id)
        result = vinted_import.refresh_item_from_details(s, fresh, details)
    if result["sold"]:
        get_notifier().send(f"SOLD on Vinted: {sku} — detected on refresh.")
        return f"{sku}: SOLD ✓"
    return f"{sku}: rebuilt {result['photos']} photos ✓"


def _crosslist_item_core(item_id: int) -> str:
    from app.platforms.ebay.adapter import (EbayError, EbayListingBlocked,
                                            EbayQuotaError)
    from app.platforms.ebay.auth import EbayAuthError
    from app.platforms.ebay.categories import CategoryService
    from app.routes.ebay import get_adapter, get_auth, mapped_category_id

    action = "ebay.crosslist"
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return "item not found"
        sku = item.sku
        if any(l.platform == Platform.EBAY and l.status == ListingStatus.ACTIVE
               for l in item.listings):
            return f"{sku}: already on eBay"
    _ensure_details(item_id)  # pull full Vinted photos + description first
    with session_scope() as s:
        fresh = s.get(Item, item_id)
        category = mapped_category_id(fresh.category)
        if not category:
            try:
                sugg = CategoryService(get_auth()).suggest(fresh.title)
                category = sugg[0]["id"] if sugg else None
            except Exception as exc:
                log_action(s, action, sku=sku, platform="ebay",
                           result="error", detail=f"category: {exc}"[:500])
                return f"{sku}: category lookup failed"
        if not category:
            return f"{sku}: no eBay category"
        try:
            from app.routes.ebay import account_for
            seller = account_for(fresh)
            ref = get_adapter(seller).publish(fresh, category_id=category)
        except (EbayQuotaError, EbayListingBlocked) as exc:
            log_action(s, action, sku=sku, platform="ebay",
                       result="error", detail=str(exc)[:1000])
            raise  # let the batch/queue stop rather than churn every item
        except (EbayError, EbayAuthError) as exc:
            log_action(s, action, sku=sku, platform="ebay",
                       result="error", detail=str(exc)[:1000])
            return f"{sku}: eBay publish failed"
        existing = next((l for l in fresh.listings if l.platform == Platform.EBAY
                         and l.status == ListingStatus.DRAFT), None)
        if existing is not None:
            existing.platform_listing_id = ref.listing_id
            existing.offer_id = ref.offer_id
            existing.url = ref.url
            existing.seller_account = seller
            existing.status = ListingStatus.ACTIVE
        else:
            fresh.listings.append(Listing(
                platform=Platform.EBAY, seller_account=seller,
                platform_listing_id=ref.listing_id, offer_id=ref.offer_id,
                url=ref.url, status=ListingStatus.ACTIVE))
        if fresh.status in NOT_LIVE or fresh.status == ItemStatus.SOLD:
            fresh.transition_to(ItemStatus.LISTED)
        log_action(s, action, sku=sku, platform="ebay", detail=f"listing {ref.listing_id}")
    get_notifier().send(f"eBay: {sku} crosslisted successfully.")
    return f"{sku}: listed on eBay ✓"


def _relist_item_core(item_id: int) -> str:
    with session_scope() as s:
        item = s.get(Item, item_id)
        sku = item.sku if item else "?"
        if item and _live_on_account(item, account_id_for_item(s, item)):
            return f"{sku}: already active on that Vinted account"
    _ensure_details(item_id)
    # back onto the account it was last listed on
    _run_vinted_publish(item_id, sku, state_task="relist",
                        account=_resolve_account(item_id))
    return f"{sku}: relist attempted"


def _prepare_photos_for_relist(item_id: int) -> int:
    """Rebuild every photo of an item before it goes back up on Vinted: derived
    fresh from the untouched original, cropped a hair on each edge, stripped of
    all metadata, saved under a new filename. Returns how many were rebuilt.

    Vinted has already seen the files from the previous listing, and a
    byte-identical re-upload is what makes a repost read as a duplicate.
    A photo whose image can't be re-derived is left exactly as it was — a
    slightly stale picture is better than a repost with a missing photo.

    Cached eBay picture URLs are deliberately kept: eBay hosts its own copy of
    the old file and has no duplicate problem, so re-uploading would just burn
    upload quota for a 2% crop."""
    from app import media

    done, failed = 0, 0
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None or not item.photos:
            return 0
        for photo in item.photos:
            try:
                fresh = media.recrop_for_relist(item.sku, photo.original_filename,
                                                photo.filename)
            except media.PhotoError as exc:
                failed += 1
                log_action(s, "vinted.relist_photos", sku=item.sku, platform="vinted",
                           result="error", detail=f"{photo.filename}: {exc}"[:500])
                continue
            photo.filename = fresh.filename
            photo.width, photo.height = fresh.width, fresh.height
            done += 1
        if done:
            item.photos_updated_at = utcnow()
            log_action(s, "vinted.relist_photos", sku=item.sku, platform="vinted",
                       detail=f"{done} photo(s) re-cropped + metadata stripped"
                              + (f", {failed} unchanged" if failed else ""))
    return done


def _vinted_relist_refresh_core(item_id: int,
                                account: AccountRef | None = None) -> str:
    """Refresh-relist a Vinted listing that's currently live:

      1. delete the live listing on Vinted (it won't allow a duplicate),
      2. rebuild the photos — metadata stripped, each cropped very slightly, so
         the repost isn't re-uploading files Vinted has already seen,
      3. fill a fresh upload form and SAVE IT AS A DRAFT.

    It stops at the draft on purpose: you finish and publish it yourself in
    Vinted > Drafts, and the next wardrobe import links the published listing
    back to this item automatically. Both browser steps go through the rate
    limiter."""
    from app.jobs import _vinted_slot_wait
    from app.platforms.base import ListingRef
    from app.platforms.vinted.adapter import VintedActionIncomplete

    # Both browser actions must be affordable BEFORE the first one runs: the
    # delete is destructive, and finding out at the repost that the hourly cap
    # is spent leaves the item deleted with nothing to publish.
    wait = _vinted_slot_wait("vinted-relist")
    if wait > 0:
        raise RateLimited(
            f"Not enough Vinted actions left this hour to delete AND repost "
            f"(~{int(wait / 60) + 1} min). Nothing was deleted.")

    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return "item not found"
        sku = item.sku
        # the listing on the account this job is FOR - taking whichever active
        # listing came first would delete another account's live listing
        active = (_live_on_account(item, account.id) if account
                  else _active_vinted_listing(item))
        if active is None:
            where = f" on {account.label}" if account else ""
            return f"{sku}: no live Vinted listing{where} to relist"
        if not item.photos:
            return f"{sku}: no photos — can't repost"
        ref = ListingRef(platform=Platform.VINTED,
                         listing_id=active.platform_listing_id, offer_id="",
                         url=active.url)
        # delete AND repost on the account the listing actually lives on
        account = get_ref(s, active.account_id)

    # 1) delete the stale listing
    try:
        _adapter(account).delist(ref)
    except VintedActionIncomplete as exc:
        log_action_safe("vinted.relist_refresh", f"{sku}: delete failed — {exc}")
        return f"{sku}: relist stopped — couldn't delete the old listing"

    with session_scope() as s:
        item = s.get(Item, item_id)
        old = _active_vinted_listing(item)
        if old is not None:
            old.status = ListingStatus.ENDED
            old.ended_at = utcnow()
        item.sync_vinted_flags()  # gone from Vinted -> not hidden/in review
        # NOT needs_relist: that flag makes the auto-relist sweep publish the
        # item unattended, which is the opposite of stopping at a draft.
        item.needs_relist = False
        item.price_dropped_at = None  # relisted — reset the 7-day clock
        if item.status == ItemStatus.LISTED and not any(
            l.status == ListingStatus.ACTIVE for l in item.listings
        ):
            item.transition_to(ItemStatus.UNLISTED)  # nothing live anywhere now

    # 2) fresh photo files: no metadata, slightly cropped, new names
    prepared = _prepare_photos_for_relist(item_id)

    # 3) fill the form — price included — and stop at a draft for you to publish
    result = _vinted_draft_core(item_id, account, with_price=True)
    if "✓" not in result:
        # The listing is already gone, so the draft is not optional. Queue it as
        # its own job rather than leaving the item deleted with nothing to show.
        from app import jobs
        queued = jobs.enqueue(item_id, "vinted-draft", account.id if account else None)
        log_action_safe("vinted.relist_refresh",
                        f"{sku}: draft step failed after delete — "
                        f"{'queued a draft job' if queued else 'draft already queued'}")
        get_notifier().send(
            f"Vinted: {sku} was deleted for a relist but the draft didn't save "
            f"({result}). I've queued the draft — it'll run when there's a slot.")
        return (f"{sku}: old listing deleted and photos refreshed; draft "
                f"re-queued after it failed — {result}")
    return (f"{sku}: old listing deleted, {prepared} photo(s) refreshed, "
            f"saved as a Vinted draft ✓ — publish it from Vinted > Drafts")


@router.post("/vinted/items/{item_id}/refresh")
def vinted_refresh_item(item_id: int, session: Session = Depends(get_session)):
    """Re-fetch this item's Vinted page and rebuild its photos + data."""
    item = _get_item(session, item_id)
    if not _latest_vinted_url(item):
        return RedirectResponse("/vinted/items?error=No Vinted URL stored for this item",
                                status_code=303)
    sku = item.sku

    def task():
        _set_state("refresh", f"{sku}: re-fetching from Vinted…")
        _set_state("refresh", _refresh_item_core(item_id))

    _spawn("refresh", task)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(f"Refreshing {sku} from its Vinted page…"),
        status_code=303,
    )


@router.post("/vinted/batch")
async def vinted_batch(request: Request):
    """Run one action across selected items sequentially. Browser-based actions
    (relist) queue one at a time; API actions (crosslist/refresh) just run."""
    form = await request.form()
    action = form.get("action", "")
    ids = [int(x) for x in form.getlist("item_ids") if str(x).isdigit()]
    cores = {"crosslist-ebay": _crosslist_item_core, "refresh": _refresh_item_core,
             "relist": _relist_item_core}
    if action not in cores:
        return RedirectResponse("/vinted/items?error=Unknown batch action", status_code=303)
    if not ids:
        return RedirectResponse("/vinted/items?error=No items selected", status_code=303)
    core = cores[action]

    from app.platforms.ebay.adapter import EbayListingBlocked, EbayQuotaError

    def task():
        results = []
        for i, item_id in enumerate(ids, 1):
            _set_state("batch", f"Batch {action}: {i}/{len(ids)}…")
            try:
                results.append(core(item_id))
            except (RateLimited, EbayQuotaError, EbayListingBlocked) as exc:
                # a shared daily/hourly cap — stop rather than fail every rest
                _set_state("batch", f"Batch stopped at {i}/{len(ids)}: {exc} "
                                    f"({len(ids) - i} not attempted)")
                get_notifier().send(f"Batch {action} stopped at {i}/{len(ids)}: {exc}")
                return
            except Exception as exc:
                results.append(f"item {item_id}: error")
                log_action_safe(f"batch.{action}", str(exc))
        done = sum(1 for r in results if "✓" in r)
        _set_state("batch", f"Batch {action} done: {done}/{len(ids)} ok. "
                            + " | ".join(results[-6:]))

    _spawn("batch", task)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(f"Batch {action} running on {len(ids)} item(s) — "
                                     "watch the status line."),
        status_code=303,
    )


def log_action_safe(action: str, detail: str) -> None:
    with session_scope() as s:
        log_action(s, action, platform="app", result="error", detail=detail[:500])


@router.post("/vinted/items/{item_id}/relist")
def vinted_relist(item_id: int, session: Session = Depends(get_session)):
    item = _get_item(session, item_id)
    if _active_vinted_listing(item):
        return RedirectResponse("/vinted/items?error=Already active on Vinted",
                                status_code=303)
    sku = item.sku

    def task():
        _set_state("relist", f"{sku}: fetching full details from Vinted…")
        _ensure_details(item_id)
        _run_vinted_publish(item_id, sku, state_task="relist")

    _spawn("relist", task)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(
            f"Relisting {sku}: browser opens with the draft pre-filled — "
            "pick category/brand/size and click Upload."),
        status_code=303,
    )


@router.post("/vinted/items/{item_id}/crosslist-ebay")
def vinted_crosslist_ebay(item_id: int, session: Session = Depends(get_session)):
    item = _get_item(session, item_id)
    if any(l.platform == Platform.EBAY and l.status == ListingStatus.ACTIVE
           for l in item.listings):
        return RedirectResponse("/vinted/items?error=Already active on eBay",
                                status_code=303)
    sku = item.sku

    def task():
        _set_state("crosslist", f"{sku}: crosslisting to eBay…")
        _set_state("crosslist", _crosslist_item_core(item_id))

    _spawn("crosslist", task)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(
            f"Crosslisting {sku} to eBay in the background — check this page "
            "or the activity log for the result."),
        status_code=303,
    )


# ---------- publish / delist ----------

def _get_item(session: Session, item_id: int) -> Item:
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


def _live_on_account(item: Item, account_id: int | None) -> Listing | None:
    """The item's live Vinted listing ON THIS ACCOUNT, if any.

    Being live on a DIFFERENT account is not a clash — that's the whole point of
    having more than one — so only the same account blocks a new listing, and
    even then only until you say to do it anyway."""
    for listing in item.listings:
        if (listing.platform == Platform.VINTED
                and listing.status == ListingStatus.ACTIVE
                and listing.account_id == account_id):
            return listing
    return None


def _active_vinted_listing(item: Item) -> Listing | None:
    for listing in item.listings:
        if listing.platform == Platform.VINTED and listing.status == ListingStatus.ACTIVE:
            return listing
    return None


def _relist_draft_fallback(s, fresh, account_id: int | None = None) -> None:
    """Auto-relist couldn't be confirmed: queue a save-as-draft job instead
    (pickers the bot can't fill, e.g. beauty categories). The queue waits out
    the rate limiter and other browser jobs — an inline save here once failed
    because the doomed publish had just burned the last slot. The import
    links the draft once the user publishes it."""
    from app import jobs
    queued = jobs.enqueue(fresh.id, "vinted-draft", account_id)
    log_action(s, "vinted.relist_draft", sku=fresh.sku, platform="vinted",
               detail="publish unconfirmed — queued save-as-draft"
                      + ("" if queued else " (already queued)"))
    get_notifier().send(
        f"Auto-relist for {fresh.sku} couldn't be completed — I've queued a "
        f"Vinted DRAFT instead. Finish it in Vinted > Drafts once it's saved; "
        f"it links up automatically when published.")


def _run_vinted_publish(item_id: int, sku: str, state_task: str = "publish",
                        assisted: bool = True,
                        account: AccountRef | None = None) -> None:
    """Shared by Publish-to-Vinted and Relist: fill the form and record the
    listing once Vinted confirms it. `assisted` (a human is watching) lets the
    bot wait for a manual finish; unattended (auto-relist) it saves a draft
    instead of waiting. `account` is the Vinted login to post on — the listing
    is recorded against it, which is what keeps later imports and relists
    pointed at the right account."""
    from app.platforms.vinted.adapter import (VintedActionIncomplete,
                                              VintedSavedAsDraft)

    if account is None:
        account = _resolve_account(item_id)
    aid = account.id if account else None
    label = account.label if account else "Vinted"
    if state_task == "relist":
        # these photos were on Vinted before — go back up as fresh files
        # (metadata stripped, slightly cropped) rather than byte-for-byte copies
        _prepare_photos_for_relist(item_id)
    _set_state(state_task, f"{sku}: browser open on {label} — review the "
                           "pre-filled draft, pick category/brand/size, "
                           "click Upload.", aid)
    with session_scope() as s:
        fresh = s.get(Item, item_id)
        if fresh is None or not fresh.photos:
            _set_state(state_task, f"{sku}: no photos available — cannot publish.", aid)
            return
        missing = [f for f in ("category", "brand", "size", "colour")
                   if not getattr(fresh, f)]
        if missing:
            _set_state(state_task,
                       f"{sku}: browser open. Heads-up: no stored "
                       f"{', '.join(missing)} — those pickers will be skipped "
                       f"(run Refresh on the item to capture them). "
                       f"Fill them by hand, then click Upload.", aid)
        try:
            ref = _adapter(account).publish(fresh, assisted=assisted)
        except VintedSavedAsDraft:
            # unattended relist couldn't fill every field, so it saved a draft.
            # Clear the flag and record a marker; the import links it once the
            # user publishes it from Vinted > Drafts.
            fresh.needs_relist = False
            _record_vinted_draft(s, fresh, aid)
            log_action(s, f"vinted.{state_task}", sku=fresh.sku, platform="vinted",
                       detail="fields unfillable — saved as draft to finish")
            _set_state(state_task,
                       f"{fresh.sku}: saved as a Vinted draft to finish.", aid)
            get_notifier().send(
                f"Vinted: auto-relist for {fresh.sku} needs fields I can't fill, "
                f"so I saved it as a DRAFT — finish it in Vinted > Drafts. It "
                f"links up automatically once published.")
            return
        except VintedActionIncomplete as exc:
            _set_state(state_task, f"{fresh.sku}: not confirmed — {exc}", aid)
            log_action(s, f"vinted.{state_task}", sku=fresh.sku, platform="vinted",
                       result="error", detail=str(exc)[:500])
            if state_task == "relist" and fresh.needs_relist:
                # an unconfirmed attempt must NOT auto-retry: the sweep would
                # open a browser every cycle all night (and the listing may
                # actually exist). Save a draft for the user to finish instead.
                fresh.needs_relist = False
                _relist_draft_fallback(s, fresh, aid)
            elif not any(l.platform == Platform.VINTED for l in fresh.listings):
                # Unconfirmed does not mean unpublished — the listing is
                # usually live, we just never saw its id. The next wardrobe
                # import meets it as an unknown listing and links it to the
                # item it belongs to... but only via a PREVIOUS Vinted listing
                # or a pending draft. An item with neither matches nothing and
                # imports as a duplicate: that is how CL-SLDDLB appeared beside
                # CL-RL9NFT, photos scraped back off Vinted and all.
                #
                # So leave the marker those matchers look for. If the listing
                # is live, the next import links it here instead of making a
                # second item; if it truly never published, the marker says
                # what it is — a draft to finish in Vinted > Drafts.
                _record_vinted_draft(s, fresh, aid)
                log_action(s, "vinted.unconfirmed_marker", sku=fresh.sku,
                           platform="vinted",
                           detail="no prior Vinted listing — left a draft marker "
                                  "so the next import links it, not duplicates it")
            return
        s.add(Listing(
            item_id=fresh.id,
            platform=Platform.VINTED,
            account_id=aid,
            platform_listing_id=ref.listing_id,
            url=ref.url,
            status=ListingStatus.ACTIVE,
        ))
        if fresh.status in NOT_LIVE or fresh.status == ItemStatus.SOLD:
            fresh.transition_to(ItemStatus.LISTED)
        fresh.needs_relist = False  # relisted — clear the auto-relist flag
        log_action(s, f"vinted.{state_task}", sku=fresh.sku, platform="vinted",
                   detail=f"listing {ref.listing_id} on {label}")
    _set_state(state_task, f"{sku} listed on Vinted [{label}] ✓", aid)
    get_notifier().send(f"Vinted [{label}]: {sku} listed successfully.")
    from app.accounts import touch
    touch(aid)


def auto_relist_pending(max_items: int = 1) -> int:
    """If vinted.auto_relist is on, republish items that sold a unit but still
    have stock (needs_relist) and no live Vinted listing. Serialised by the
    browser lock and capped per run to stay gentle. Returns how many were
    spawned."""
    from app.config import load_yaml
    if not (load_yaml().get("vinted", {}) or {}).get("auto_relist", False):
        return 0
    with session_scope() as s:
        candidates = [
            (i.id, i.sku, get_ref(s, account_id_for_item(s, i)))
            for i in s.scalars(select(Item).where(
                Item.needs_relist == True,  # noqa: E712
                Item.status == ItemStatus.LISTED,
            )).all()
            if i.remaining > 0 and i.photos and _active_vinted_listing(i) is None
        ]
        # an item belonging to a paused account waits for it to come back
        candidates = [c for c in candidates
                      if c[2] is None or c[2].enabled][:max_items]
    for item_id, sku, account in candidates:
        # unattended: assisted=False so unfillable items save a draft rather
        # than wait for a manual click nobody is watching for. Each item is
        # reposted on the account it sold on, never on whichever is default.
        _spawn("relist", lambda iid=item_id, sk=sku, acc=account:
               _run_vinted_publish(iid, sk, "relist", assisted=False, account=acc),
               account.id if account else None)
        get_notifier().send(
            f"Vinted [{account.label if account else 'Vinted'}]: auto-relisting "
            f"{sku} for the next unit…")
    return len(candidates)


@router.post("/items/{item_id}/publish/vinted")
def publish_to_vinted(item_id: int, session: Session = Depends(get_session),
                      account_id: int = Form(0), force: str = Form("")):
    item = _get_item(session, item_id)
    if not item.photos:
        return RedirectResponse(f"/items/{item.id}?error=Add photos first",
                                status_code=303)
    account = get_ref(session, account_id or account_id_for_item(session, item))
    aid = account.id if account else None
    # An item may legitimately be up on more than one account. A second listing
    # on the SAME account is allowed too — Vinted may treat it as a duplicate,
    # which is the seller's call to make, not ours — but only if asked for.
    if _live_on_account(item, aid) is not None and not force:
        return RedirectResponse(
            f"/items/{item.id}?error=" + quote(
                f"Already listed on Vinted [{account.label if account else 'Vinted'}]"
                f" — tick 'list it anyway' to post a second copy"),
            status_code=303)
    sku = item.sku

    _spawn("publish", lambda: _run_vinted_publish(item_id, sku, account=account), aid)
    return RedirectResponse(
        f"/items/{item.id}?msg=" + quote(
            f"Browser opening on “{account.label if account else 'Vinted'}” — review "
            "the pre-filled draft and click Upload. The listing is recorded "
            "automatically once Vinted confirms it."),
        status_code=303,
    )


@router.post("/items/{item_id}/vinted-draft")
def vinted_draft(item_id: int, session: Session = Depends(get_session),
                 account_id: int = Form(0), force: str = Form("")):
    """Fill the Vinted upload form and save it as a DRAFT (not published) for
    the seller to finish in Vinted > Drafts."""
    item = _get_item(session, item_id)
    if not item.photos:
        return RedirectResponse(f"/items/{item.id}?error=Add photos first",
                                status_code=303)
    account = get_ref(session, account_id or account_id_for_item(session, item))
    aid = account.id if account else None
    if _live_on_account(item, aid) is not None and not force:
        return RedirectResponse(
            f"/items/{item.id}?error=" + quote(
                "Already listed on Vinted — tick 'list it anyway' for a second copy"),
            status_code=303)
    sku = item.sku

    _spawn("vinted-draft",
           lambda: _set_state("draft",
                              _vinted_draft_core(item_id, account, force=bool(force)),
                              aid), aid)
    return RedirectResponse(
        f"/items/{item.id}?msg=" + quote(
            "Browser opening — it'll fill the form and save it as a Vinted draft "
            "for you to finish in Vinted > Drafts."),
        status_code=303,
    )


def _live_listing_we_thought_was_gone(item: Item, account_id: int | None):
    """The item's most recent Vinted listing on this account that we recorded as
    ended/sold but that Vinted still serves, or None.

    Our record can be wrong — a delete that didn't take, a verification that
    couldn't read the page — and that is how a draft ends up duplicating a live
    listing. One anonymous fetch settles it. An unreadable answer is NOT treated
    as "still live": that would stall every draft whenever Vinted throttles."""
    from app import vinted_import

    candidates = [l for l in item.listings
                  if l.platform == Platform.VINTED
                  and l.account_id == account_id
                  and l.status in (ListingStatus.ENDED, ListingStatus.SOLD)
                  and l.platform_listing_id]
    if not candidates:
        return None
    listing = sorted(candidates, key=lambda l: l.id)[-1]
    url = listing.url or f"https://www.vinted.co.uk/items/{listing.platform_listing_id}"
    return listing if vinted_import.listing_gone_http(url) is False else None


def _vinted_draft_core(item_id: int, account: AccountRef | None = None,
                       with_price: bool = False, force: bool = False) -> str:
    """Fill the Vinted form and save as a draft (synchronous — used by the
    background job queue and the direct button), on `account`'s login.
    `with_price` fills the price in as well — see VintedAdapter.save_draft."""
    if account is None:
        account = _resolve_account(item_id)
    aid = account.id if account else None
    with session_scope() as s:
        fresh = s.get(Item, item_id)
        if fresh is None:
            return "item not found"
        sku = fresh.sku
        clash = _live_on_account(fresh, aid)
        if clash is not None and not force:
            return (f"{sku}: already live on "
                    f"{account.label if account else 'this account'} "
                    f"(listing {clash.platform_listing_id}) — tick "
                    f"'list it anyway' to add a second copy")
        if not fresh.photos:
            return f"{sku}: no photos — cannot draft."
        blocker = None if force else _live_listing_we_thought_was_gone(fresh, aid)
        if blocker is not None:
            # Drafting now would put a second copy of a live listing up — the
            # exact duplicate you'd then have to delete by hand. Trust Vinted
            # over our own record and put the listing back.
            blocker.status = ListingStatus.ACTIVE
            blocker.ended_at = None
            if fresh.status == ItemStatus.DELISTED:
                fresh.transition_to(ItemStatus.LISTED)
            log_action(s, "vinted.draft_blocked", sku=sku, platform="vinted",
                       result="error",
                       detail=f"listing {blocker.platform_listing_id} is still live "
                              f"on Vinted — draft skipped, listing restored")
            get_notifier().send(
                f"Vinted: skipped the draft for {sku} — listing "
                f"{blocker.platform_listing_id} is still live on Vinted, so a "
                f"draft would have duplicated it. I've marked it live again.")
            return (f"{sku}: skipped — listing {blocker.platform_listing_id} is "
                    f"still live on Vinted (no duplicate made)")
        try:
            _adapter(account).save_draft(fresh, with_price=with_price)
            # marker so a later import OF THIS ACCOUNT links the published draft
            _record_vinted_draft(s, fresh, aid)
            log_action(s, "vinted.draft", sku=sku, platform="vinted",
                       detail="saved as Vinted draft"
                              + (f" on {account.label}" if account else ""))
            return f"{sku}: Vinted draft saved ✓"
        except Exception as exc:
            log_action(s, "vinted.draft", sku=sku, platform="vinted",
                       result="error", detail=str(exc)[:500])
            return f"{sku}: draft failed — {exc}"


def _vinted_update_core(item_id: int, account: AccountRef | None = None,
                        price_only: bool = False, percent_off=None) -> str:
    """Push what the inventory says to the item's live Vinted listing.

    `price_only` sends the price and nothing else — a markdown has no business
    rewriting a title or description, least of all one edited on Vinted since.

    The stored values are already correct by the time this runs; this is the
    browser half, queued so edits are spaced out like every other Vinted action.
    Editing in place keeps the listing's age, views and favourites, which a
    delete-and-repost throws away."""
    from app.platforms.base import ListingRef
    from app.platforms.vinted.adapter import VintedActionIncomplete
    from app.platforms.vinted.util import build_listing_fields

    if account is None:
        account = _resolve_account(item_id)
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return "item not found"
        sku = item.sku
        listing = _active_vinted_listing(item)
        if listing is None:
            return f"{sku}: no live Vinted listing to update"
        fields = build_listing_fields(item)      # same title/description/price
        price = item.effective_price(Platform.VINTED)   # rules as a fresh listing
        if price_only:
            fields = {"title": None, "description": None}
        if percent_off is not None:
            # the discount comes off the live listing's own price, read from the
            # edit form — `price` here is only a fallback for the message
            price = None
        ref = ListingRef(platform=Platform.VINTED,
                         listing_id=listing.platform_listing_id, url=listing.url)
    try:
        result = _adapter(account).update_listing(
            ref, price=price, title=fields["title"],
            description=fields["description"], percent_off=percent_off)
    except VintedActionIncomplete as exc:
        log_action_safe("vinted.update", f"{sku}: {exc}")
        return f"{sku}: update not confirmed — {exc}"
    if result.get("unchanged"):
        if result.get("reason"):
            return (f"{sku}: £{result['from']:.2f} is too low to take "
                    f"{percent_off}% off — left alone")
        if price_only:
            return (f"{sku}: Vinted price already matches"
                    if price is None else f"{sku}: Vinted price is already £{price:.2f}")
        return f"{sku}: Vinted listing already matches — nothing retyped"

    applied = result.get("applied_price")
    if applied is not None:
        # what the listing now says is the truth; make the inventory agree
        with session_scope() as s:
            item = s.get(Item, item_id)
            item.price_vinted = applied
            item.price_dropped_at = utcnow()
            log_action(s, "vinted.price_drop", sku=sku, platform="vinted",
                       detail=(f"-{percent_off}% off the live price: "
                               f"{result.get('from')} -> {applied}")
                              if percent_off is not None else
                              f"price set to {applied}")
        if percent_off is not None:
            return (f"{sku}: £{result['from']:.2f} -> £{applied:.2f} "
                    f"(-{percent_off}%) on Vinted ✓")
        price = applied
    changed = "price" if price_only else "title/description/price"
    with session_scope() as s:
        item = s.get(Item, item_id)
        log_action(s, "vinted.update", sku=sku, platform="vinted",
                   detail=f"listing {ref.listing_id} updated: {changed} "
                          f"(£{price:.2f})")
    return (f"{sku}: Vinted price set to £{price:.2f} ✓" if price_only
            else f"{sku}: Vinted listing updated (£{price:.2f}) ✓")


# A listing this old has stopped being seen. 14 days is the point the current
# wardrobe crosses: the oldest live ones are 25 days at full price.
STALE_DAYS = 14
# Don't re-cut something just cut — a drop needs time to do its work, and
# repeated markdowns on the same item read as a fire sale.
RECUT_DAYS = 7


def _stale_vinted_listings(session, days: int = STALE_DAYS, percent=None):
    """Live Vinted listings old enough to be worth marking down, with what the
    drop would do to each. Read-only — this is what the preview page shows and
    what its button then acts on."""
    from datetime import timedelta
    from app.pricing import drop_price
    from app.models import utcnow

    now = utcnow()
    rows = []
    for listing in session.scalars(select(Listing).where(
            Listing.platform == Platform.VINTED,
            Listing.status == ListingStatus.ACTIVE)).all():
        item = listing.item
        if item is None or listing.created_at is None:
            continue
        made = listing.created_at
        if made.tzinfo is None:
            made = made.replace(tzinfo=timezone.utc)
        age = (now - made).days
        if age < days:
            continue
        if item.price_dropped_at is not None:
            cut = item.price_dropped_at
            if cut.tzinfo is None:
                cut = cut.replace(tzinfo=timezone.utc)
            if (now - cut).days < RECUT_DAYS:
                continue          # cut recently — let it breathe
        was = item.effective_price(Platform.VINTED)
        now_price = drop_price(was, percent) if percent is not None else None
        if percent is not None and now_price is None:
            continue              # too low to cut without going under Vinted's floor
        account = session.get(VintedAccount, listing.account_id)
        rows.append({"item": item, "listing": listing, "days": age,
                     "was": was, "now": now_price,
                     "account": account.label if account else ""})
    rows.sort(key=lambda r: -r["days"])
    return rows


@router.get("/vinted/price-drop/stale", response_class=HTMLResponse)
def stale_price_drop_page(request: Request, percent: str = "10",
                          days: str = str(STALE_DAYS),
                          session: Session = Depends(get_session)):
    """Preview: exactly which listings a markdown would touch, and to what.

    Nothing happens on this page. It exists so the button underneath is pressed
    with the whole list in view rather than on trust."""
    from app.config import load_yaml_live
    from app.jobs import _in_price_drop_window
    from app.pricing import PriceDropError, parse_percent

    try:
        pct = parse_percent(percent)
    except PriceDropError:
        pct = Decimal("10")
    try:
        day_count = max(0, int(days))
    except ValueError:
        day_count = STALE_DAYS

    rows = _stale_vinted_listings(session, day_count, pct)
    cfg = load_yaml_live().get("vinted", {}) or {}
    from app.auto_list import window_label
    return templates.TemplateResponse(request, "price_drop_stale.html", {
        "rows": rows,
        "percent": pct,
        "days": day_count,
        "recut_days": RECUT_DAYS,
        "total_was": sum((r["was"] for r in rows), Decimal("0")),
        "total_now": sum((r["now"] for r in rows if r["now"]), Decimal("0")),
        "window": window_label(int(cfg.get("price_drop_window_start", 9) or 0),
                               int(cfg.get("price_drop_window_end", 21) or 0)),
        "in_window": _in_price_drop_window(),
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


@router.post("/vinted/price-drop")
async def vinted_price_drop(request: Request):
    """Cut the Vinted price of the selected items by a percentage.

    Two halves: the stored price changes immediately (so the inventory is right
    and any relist uses the new figure), and a queued browser job pushes each
    one to Vinted — a live listing's price can only be edited through the site,
    and those actions are rate-limited like every other.

    Only `price_vinted` moves. The eBay price is left alone: a Vinted markdown
    isn't a reason to undercut yourself on a platform with different fees."""
    from app import jobs
    from app.pricing import PriceDropError, drop_price, parse_percent

    form = await request.form()
    ids = [int(x) for x in form.getlist("item_ids") if str(x).isdigit()]
    dest = form.get("next") or "/"
    sep = "&" if "?" in dest else "?"
    try:
        percent = parse_percent(form.get("percent", ""))
    except PriceDropError as exc:
        return RedirectResponse(f"{dest}{sep}error=" + quote(str(exc)), status_code=303)
    if not ids:
        return RedirectResponse(f"{dest}{sep}error=" + quote("Select at least one item"),
                                status_code=303)

    to_queue, offline, skipped = [], 0, []
    with session_scope() as s:
        for item_id in ids:
            item = s.get(Item, item_id)
            if item is None:
                continue
            listing = _active_vinted_listing(item)
            if listing is not None:
                # The discount is worked out against the price the listing is
                # LIVE at, which only the edit form knows for certain — the
                # stored price drifts whenever it's changed on Vinted directly.
                to_queue.append((item.id, listing.account_id))
                continue
            # nothing live to read: fall back to the stored price
            was = item.effective_price(Platform.VINTED)
            now = drop_price(was, percent)
            if now is None:
                skipped.append(item.sku)
                continue
            item.price_vinted = now
            item.price_dropped_at = utcnow()
            offline += 1
            log_action(s, "vinted.price_drop", sku=item.sku, platform="vinted",
                       detail=f"-{percent:g}%: {was:.2f} -> {now:.2f} "
                              f"(not live — stored only)")

    queued = sum(1 for item_id, account_id in to_queue
                 if jobs.enqueue(item_id, "vinted-price", account_id,
                                 payload=f"{percent:g}"))
    parts = []
    if queued:
        parts.append(f"{queued} listing(s) queued for -{percent:g}% off their "
                     f"live Vinted price")
    if offline:
        parts.append(f"{offline} not live — stored price dropped {percent:g}%")
    if skipped:
        parts.append(f"{len(skipped)} skipped (no price, or too low to cut)")
    if not parts:
        parts.append("Nothing to drop")
    return RedirectResponse(f"{dest}{sep}msg=" + quote(" — ".join(parts)),
                            status_code=303)


@router.post("/items/{item_id}/vinted/update")
def push_item_to_vinted(item_id: int, request: Request,
                        session: Session = Depends(get_session),
                        next: str = Form("")):
    """Queue an edit of this item's live Vinted listing from what's stored."""
    from app import jobs
    from app.accounts import account_id_for_item

    item = _get_item(session, item_id)
    dest = next or f"/items/{item.id}"
    sep = "&" if "?" in dest else "?"
    if _active_vinted_listing(item) is None:
        return RedirectResponse(f"{dest}{sep}error=" + quote(
            "This item has no live Vinted listing to update."), status_code=303)
    queued = jobs.enqueue(item_id, "vinted-update", account_id_for_item(session, item))
    return RedirectResponse(f"{dest}{sep}msg=" + quote(
        f"Queued a Vinted update for {item.sku} — title, description and price."
        if queued else f"A Vinted update for {item.sku} is already queued."),
        status_code=303)


@router.post("/vinted/relist-now")
def relist_now():
    """Manually trigger the auto-relist sweep (republish items that sold a unit
    but still have stock). Ignores the auto_relist config gate."""
    with session_scope() as s:
        pending = [i.id for i in s.scalars(select(Item).where(
            Item.needs_relist == True, Item.status == ItemStatus.LISTED)).all()  # noqa: E712
            if i.remaining > 0 and i.photos and _active_vinted_listing(i) is None]
    if not pending:
        return RedirectResponse("/vinted/items?msg=Nothing+pending+to+relist",
                                status_code=303)
    item_id = pending[0]
    with session_scope() as s:
        item = s.get(Item, item_id)
        sku = item.sku
        account = get_ref(s, account_id_for_item(s, item))
    _spawn("relist",
           lambda: _run_vinted_publish(item_id, sku, "relist", account=account),
           account.id if account else None)
    return RedirectResponse(
        "/vinted/items?msg=" + quote(f"Relisting {sku} — browser opening…"),
        status_code=303)


@router.post("/items/{item_id}/vinted/link")
def link_vinted_listing(item_id: int, session: Session = Depends(get_session),
                        url: str = Form(""), account_id: int = Form(0)):
    """Record a Vinted listing manually — for when a post went live but the
    browser crashed/closed before the app could auto-record it. Paste the
    Vinted item URL (or just its numeric id)."""
    item = _get_item(session, item_id)
    m = re.search(r"/items/(\d+)", url) or re.fullmatch(r"\s*(\d+)\s*", url)
    if not m:
        return RedirectResponse(
            f"/items/{item.id}?error={quote('Paste a Vinted item link like https://www.vinted.co.uk/items/123456789')}",
            status_code=303)
    listing_id = m.group(1)
    clean_url = f"https://www.vinted.co.uk/items/{listing_id}"
    account = get_ref(session, account_id or account_id_for_item(session, item))
    aid = account.id if account else None

    existing = session.scalar(select(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.platform_listing_id == listing_id,
    ))
    if existing is not None:
        existing.status = ListingStatus.ACTIVE
        existing.ended_at = None
        if existing.item_id != item.id:
            existing.item_id = item.id
        existing.url = clean_url
        existing.account_id = aid
    else:
        session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                            account_id=aid, platform_listing_id=listing_id,
                            url=clean_url, status=ListingStatus.ACTIVE))
    if item.status in NOT_LIVE or item.status == ItemStatus.SOLD:
        item.transition_to(ItemStatus.LISTED)
    item.in_review = False
    log_action(session, "vinted.link", sku=item.sku, platform="vinted",
               detail=f"linked listing {listing_id}"
                      + (f" on {account.label}" if account else ""))
    session.commit()
    return RedirectResponse(
        f"/items/{item.id}?msg={quote('Vinted listing ' + listing_id + ' recorded.')}",
        status_code=303)


def _vinted_delist_core(item_id: int, account: AccountRef | None = None) -> str:
    """End the item's live Vinted listing on `account` (or wherever it's live).

    Shared by the delist button and the queued job an eBay sale raises: one
    implementation, so both verify the delete the same way and neither marks a
    listing ended that is still up."""
    from app.platforms.base import ListingRef
    from app.platforms.vinted.adapter import VintedActionIncomplete

    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return "item not found"
        sku = item.sku
        listing = (_live_on_account(item, account.id) if account
                   else _active_vinted_listing(item))
        if listing is None:
            where = f" on {account.label}" if account else ""
            return f"{sku}: no live Vinted listing{where} to delist"
        listing_pk = listing.id
        ref = ListingRef(platform=Platform.VINTED,
                         listing_id=listing.platform_listing_id, url=listing.url)
        target = account or get_ref(s, listing.account_id)

    try:
        _adapter(target).delist(ref)
    except VintedActionIncomplete as exc:
        log_action_safe("vinted.delist", f"{sku}: not confirmed — {exc}")
        return f"{sku}: delist not confirmed — {exc}"

    with session_scope() as s:
        fresh_listing = s.get(Listing, listing_pk)
        fresh_item = s.get(Item, item_id)
        fresh_listing.status = ListingStatus.ENDED
        fresh_listing.ended_at = utcnow()
        fresh_item.sync_vinted_flags()
        if fresh_item.status == ItemStatus.LISTED and not any(
            l.status == ListingStatus.ACTIVE for l in fresh_item.listings
        ):
            fresh_item.transition_to(ItemStatus.UNLISTED)
        log_action(s, "vinted.delist", sku=fresh_item.sku, platform="vinted",
                   detail=f"listing {fresh_listing.platform_listing_id}"
                          + (f" on {target.label}" if target else ""))
    return f"{sku}: delisted from Vinted ✓"


@router.post("/items/{item_id}/delist/vinted")
def delist_from_vinted(item_id: int, session: Session = Depends(get_session),
                       account_id: int = Form(0)):
    item = _get_item(session, item_id)
    live = item.active_listings(Platform.VINTED)
    listing = next((l for l in live if l.account_id == account_id), None) if account_id \
        else (live[0] if live else None)
    if listing is None:
        return RedirectResponse(f"/items/{item.id}?error=No active Vinted listing",
                                status_code=303)
    account = get_ref(session, listing.account_id)
    aid = account.id if account else None
    sku = item.sku

    def task():
        _set_state("delist", f"Delisting {sku} from Vinted…", aid)
        _set_state("delist", _vinted_delist_core(item_id, account), aid)

    _spawn("delist", task, aid)
    return RedirectResponse(
        f"/items/{item.id}?msg=" + quote("Delisting on Vinted — watch the browser window."),
        status_code=303,
    )

def _ebay_delist_any_account():
    """The shared delist callable — see app.routes.ebay."""
    from app.routes.ebay import ebay_delist_any_account
    return ebay_delist_any_account()
