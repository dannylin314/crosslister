import json
import re
from urllib.parse import parse_qs, quote, unquote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import ebay_settings
from app.db import get_session, session_scope
from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    NOT_LIVE,
    Platform,
    log_action,
    utcnow,
)
from app.paths import PROJECT_ROOT
from app.platforms.base import ListingRef
from app.platforms.ebay.adapter import EbayAdapter, EbayError
from app.platforms.ebay import auth as ebay_auth
from app.platforms.ebay.auth import EbayAuth, EbayAuthError
from app.platforms.ebay.categories import CategoryService
from app.templating import templates

router = APIRouter()

MAPPINGS_PATH = PROJECT_ROOT / "mappings" / "categories.json"


def get_auth(account: str = "") -> EbayAuth:
    """Auth for one seller account (the default when unnamed).

    The keyset in config is the application; the user token decides which
    seller it acts for, so one keyset serves every account you connect."""
    return EbayAuth(ebay_settings(), account=account)


def get_adapter(account: str = "") -> EbayAdapter:
    return EbayAdapter(get_auth(account), ebay_settings())


def ebay_delist_any_account():
    """A delist callable that acts as whichever seller owns the listing.

    One keyset serves several accounts, but a token for one seller cannot end
    another seller's listing — so the account travels with the call.

    delist() withdraws an Inventory-API offer, which a listing made BY HAND on
    eBay hasn't got (31 of the 75 live ones). Those fall back to
    EndFixedPriceItem, which works off the listing id whatever created it —
    otherwise a cross-delist raises on half the inventory and the copy stays
    live to be sold twice."""
    def delist(ref, account: str = ""):
        adapter = get_adapter(account)
        if getattr(ref, "offer_id", ""):
            adapter.delist(ref)
        else:
            adapter.end_listing(str(ref.listing_id))
    return delist

def account_for(item: Item | None = None, chosen: str = "") -> str:
    """Which eBay account an action should use: the one you picked, else the
    one this item is already listed on, else the default."""
    if chosen:
        return chosen
    if item is not None:
        for listing in item.listings:
            if listing.platform == Platform.EBAY and listing.seller_account:
                return listing.seller_account
    return ebay_auth.default_account()


def mapped_category_id(internal_category: str) -> str | None:
    if not internal_category or not MAPPINGS_PATH.exists():
        return None
    mapping = json.loads(MAPPINGS_PATH.read_text(encoding="utf-8"))
    entry = mapping.get(internal_category) or {}
    cat_id = entry.get("ebay_category_id")
    return str(cat_id) if cat_id else None


# ---------- connection UI ----------

@router.get("/ebay", response_class=HTMLResponse)
def ebay_status(request: Request):
    # the eBay connection UI now lives on the combined /accounts page
    q = request.url.query
    return RedirectResponse("/accounts" + (f"?{q}" if q else ""), status_code=307)


@router.post("/ebay/import")
def ebay_import_listings(account: str = Form("")):
    """Pull a seller account's active eBay listings into the inventory so they
    can be crosslisted to Vinted. API-only (Browse), no browser.

    Listings you made by hand on eBay come in the same way: the import matches
    each one to an existing item by title and links it, rather than making a
    duplicate. With no account named, every connected account is imported."""
    from app.notifier import get_notifier
    from app.routes.vinted import _set_state, _spawn

    who = account or "all accounts"

    def task():
        from app import ebay_import
        _set_state("ebay-import", f"Importing eBay listings ({who})…")
        stats = ebay_import.import_ebay_listings(
            progress=lambda m: _set_state("ebay-import", f"eBay import: {m}"),
            account=account)
        msg = (f"eBay import done: {stats['imported']} new items, "
               f"{stats['linked']} linked to existing items, "
               f"{stats['known']} already tracked.")
        if stats["photo_failures"]:
            msg += f" ({stats['photo_failures']} photos failed to download.)"
        _set_state("ebay-import", msg)
        get_notifier().send(msg)

    _spawn("ebay-import", task)
    return RedirectResponse(
        "/ebay/items?msg=" + quote(f"Import running for {who} — new items appear "
                                   f"here as they come in."),
        status_code=303,
    )


def promote_active_listings(account: str = "", progress=None) -> dict:
    """Add every live eBay listing to its account's Promoted Listings campaign.

    Promotion only ever ran at publish time, so anything listed before it was
    switched on — or while the campaign cache was handing one account the
    other's campaign id — is live and unpromoted, with nothing in the app to
    say so. adapter.promote() is idempotent, so this is safe to re-run: an ad
    that already exists is left alone.

    Each listing is promoted AS the account that owns it; a campaign belongs
    to one seller."""
    from app.db import session_scope
    from app.models import Listing, ListingStatus, Platform, log_action

    stats = {"promoted": 0, "failed": 0, "skipped": 0}
    with session_scope() as session:
        rows = [(l.item.sku, l.platform_listing_id, l.seller_account or "")
                for l in session.scalars(select(Listing).where(
                    Listing.platform == Platform.EBAY,
                    Listing.status == ListingStatus.ACTIVE))
                if l.item is not None
                and (not account or (l.seller_account or "") == account)]

    rate = ebay_settings().promote_ad_rate
    for index, (sku, listing_id, seller) in enumerate(rows, 1):
        if progress:
            progress(f"{index}/{len(rows)} {sku}")
        try:
            get_adapter(seller).promote(sku, rate, listing_id=str(listing_id))
            stats["promoted"] += 1
        except Exception as exc:      # one listing must not stop the rest
            stats["failed"] += 1
            with session_scope() as session:
                log_action(session, "ebay.promote", sku=sku, platform="ebay",
                           result="error", detail=str(exc)[:300])
    with session_scope() as session:
        log_action(session, "ebay.promote_all", platform="ebay",
                   detail=f"{stats['promoted']} promoted, {stats['failed']} failed"
                          + (f" on {account}" if account else " across all accounts"))
    return stats


@router.post("/ebay/promote-all")
def ebay_promote_all(account: str = Form("")):
    """Promote every live listing — for the ones that went up unpromoted."""
    from app.notifier import get_notifier
    from app.routes.vinted import _set_state, _spawn

    who = account or "all accounts"

    def task():
        _set_state("ebay-promote", f"Promoting live eBay listings ({who})…")
        stats = promote_active_listings(
            account, progress=lambda m: _set_state("ebay-promote", f"Promoting {m}"))
        msg = (f"Promoted Listings: {stats['promoted']} live listing(s) added "
               f"at {ebay_settings().promote_ad_rate}% ({who})")
        if stats["failed"]:
            msg += f" — {stats['failed']} failed, see Activity"
        _set_state("ebay-promote", msg)
        get_notifier().send(msg)

    _spawn("ebay-promote", task)
    return RedirectResponse(
        "/ebay/items?msg=" + quote(f"Promoting live listings for {who} — "
                                   f"this runs in the background."),
        status_code=303,
    )


@router.post("/ebay/reoptimise")
def ebay_reoptimise(dry: str = Form("")):
    """One-off SEO pass over every LIVE eBay listing: re-apply the optimised
    title + full item specifics in place (Inventory API for ours, Trading
    ReviseFixedPriceItem for imported). dry=1 previews the changes without
    touching anything. Runs in the background; progress on the /accounts page."""
    from app.notifier import get_notifier
    from app.platforms.ebay.adapter import EbayQuotaError
    from app.routes.vinted import _set_state, _spawn

    dry_run = str(dry) in ("1", "true", "yes", "on")

    def task():
        adapter = get_adapter()
        if not adapter.auth.connected:
            _set_state("ebay-seo", "eBay isn't connected — connect it first.")
            return
        with session_scope() as s:
            rows = [(l.id, l.item_id, l.platform_listing_id, l.offer_id)
                    for l in s.scalars(select(Listing).where(
                        Listing.platform == Platform.EBAY,
                        Listing.status == ListingStatus.ACTIVE))]
        verb = "Previewing" if dry_run else "Re-optimising"
        _set_state("ebay-seo", f"{verb} {len(rows)} eBay listing(s)…")
        done = changed = failed = 0
        previews: list[str] = []
        for i, (_lid, item_id, listing_id, offer_id) in enumerate(rows, 1):
            with session_scope() as s:
                item = s.get(Item, item_id)
                if item is None or not listing_id:
                    continue
                try:
                    r = adapter.reoptimise_listing(item, listing_id, offer_id,
                                                   dry_run=dry_run)
                except EbayQuotaError as exc:
                    _set_state("ebay-seo",
                               f"Stopped at {i}/{len(rows)} — {exc} "
                               f"({changed} updated so far).")
                    return
                except Exception as exc:  # noqa: BLE001 — keep going past a bad listing
                    failed += 1
                    log_action(s, "ebay.reoptimise", sku=item.sku, platform="ebay",
                               result="error", detail=str(exc)[:500])
                    continue
                done += 1
                if r["old_title"] != r["new_title"] or r["new_specifics"] != r["old_specifics"]:
                    changed += 1
                    if dry_run and len(previews) < 12:
                        previews.append(
                            f"{item.sku}: “{r['old_title'][:40]}” → “{r['new_title'][:60]}” "
                            f"[specifics {r['old_specifics']}→{r['new_specifics']}]")
                if not dry_run:
                    log_action(s, "ebay.reoptimise", sku=item.sku, platform="ebay",
                               detail=f"{r['path']}: {r['new_specifics']} specifics")
            _set_state("ebay-seo", f"{verb} {i}/{len(rows)}… ({changed} to change)"
                       if dry_run else f"Re-optimising {i}/{len(rows)}… ({changed} updated)")
        if dry_run:
            head = (f"Preview: {changed}/{done} listing(s) would change "
                    f"({failed} unreadable). Examples:\n" + "\n".join(previews))
            _set_state("ebay-seo", head)
        else:
            msg = (f"eBay SEO pass done: {changed}/{done} listing(s) updated"
                   + (f", {failed} failed" if failed else "") + ".")
            _set_state("ebay-seo", msg)
            get_notifier().send(msg)

    _spawn("ebay-seo", task)
    note = ("Previewing SEO changes — see the result below in a moment."
            if dry_run else
            "Re-optimising live eBay listings in the background.")
    return RedirectResponse("/accounts?msg=" + quote(note), status_code=303)


@router.get("/ebay/connect")
def ebay_connect():
    settings = ebay_settings()
    if not settings.configured:
        return RedirectResponse("/ebay?error=Fill in EBAY_CLIENT_ID, EBAY_CLIENT_SECRET "
                                "and EBAY_REDIRECT_URI in .env first", status_code=303)
    return RedirectResponse(EbayAuth(settings).consent_url(), status_code=303)


@router.get("/ebay/callback")
def ebay_callback(request: Request, session: Session = Depends(get_session)):
    code = request.query_params.get("code")
    if not code:
        return RedirectResponse("/ebay?error=No code in callback", status_code=303)
    return _exchange(code, session)


def normalize_auth_code(raw: str) -> str:
    """Accept whatever the user pastes: a bare code, a URL-encoded code
    (v%5E1.1%23... straight from the address bar), or the entire redirect URL
    (https://...?code=...&expires_in=...). eBay codes contain ^ and # which
    show up percent-encoded in the browser; posting them as-is would
    double-encode, so we always decode to the raw code here."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    # Full URL or a bare "code=...&expires_in=..." query fragment
    if "code=" in raw:
        query = raw.split("?", 1)[1] if "?" in raw else raw
        params = parse_qs(query)
        if params.get("code"):
            return params["code"][0]  # parse_qs already percent-decodes
    # Bare code, possibly still percent-encoded
    return unquote(raw) if "%" in raw else raw


@router.post("/ebay/code")
def ebay_manual_code(session: Session = Depends(get_session), code: str = Form(...)):
    """Fallback: paste the ?code=... value by hand if the redirect can't reach
    localhost (e.g. RuName points at eBay's 'auth accepted' page)."""
    normalized = normalize_auth_code(code)
    if not normalized:
        return RedirectResponse(
            "/ebay?error=" + quote("No authorization code found in what you pasted"),
            status_code=303,
        )
    return _exchange(normalized, session)


def _exchange(code: str, session: Session):
    auth = get_auth()
    try:
        auth.exchange_code(code)
    except EbayAuthError as exc:
        return RedirectResponse(f"/ebay?error={quote(str(exc)[:300])}", status_code=303)

    # Consent never says whose account it was, so ask before filing the token:
    # otherwise a second account's token overwrites the first one's slot.
    label = ""
    try:
        label = EbayAdapter(auth, ebay_settings()).connected_user_id()
    except Exception:                      # named later by the accounts page
        pass
    auth.adopt_account(label or ebay_auth.PENDING)

    log_action(session, "ebay.connected", platform="ebay",
               detail=f"connected {label}" if label else "connected")
    session.commit()
    note = f"Connected to eBay as {label}" if label else "Connected to eBay"
    return RedirectResponse("/accounts?msg=" + quote(note), status_code=303)


# ---------- accounts ----------

@router.post("/ebay/accounts/default")
def ebay_set_default(account: str = Form(...)):
    ok = ebay_auth.set_default_account(account)
    note = (f"eBay actions now go to {account} unless you pick another"
            if ok else f"No connected eBay account called {account}")
    return RedirectResponse("/accounts?" + ("msg=" if ok else "error=") + quote(note),
                            status_code=303)


@router.post("/ebay/accounts/forget")
def ebay_forget(session: Session = Depends(get_session), account: str = Form(...)):
    """Sign one seller account out. Its listings stay on eBay and keep their
    seller_account tag - this only drops the token."""
    ok = ebay_auth.forget_account(account)
    if ok:
        log_action(session, "ebay.account_removed", platform="ebay", detail=account)
        session.commit()
    note = (f"Signed out of {account}. Its listings are untouched."
            if ok else f"No connected eBay account called {account}")
    return RedirectResponse("/accounts?" + ("msg=" if ok else "error=") + quote(note),
                            status_code=303)


# ---------- category suggestions ----------

@router.get("/ebay/suggest", response_class=HTMLResponse)
def ebay_suggest(request: Request, q: str = ""):
    try:
        suggestions = CategoryService(get_auth()).suggest(q)
    except Exception as exc:  # surfaced inline in the UI, not a 500
        return HTMLResponse(f'<p class="warnings">Suggestion lookup failed: {exc}</p>')
    return templates.TemplateResponse(
        request, "partials/category_suggestions.html", {"suggestions": suggestions}
    )


# ---------- publish / delist ----------

def _get_item(session: Session, item_id: int) -> Item:
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


def _active_ebay_listing(item: Item, seller: str | None = None) -> Listing | None:
    """The item's live eBay listing, optionally on one seller account.

    With a seller named, being live on a DIFFERENT account is not a clash: the
    same stock is deliberately listed on both for exposure, and a sale on one
    ends the other. Without one, any live eBay listing counts."""
    for listing in item.listings:
        if listing.platform != Platform.EBAY or listing.status != ListingStatus.ACTIVE:
            continue
        if seller is None or (listing.seller_account or "") == seller:
            return listing
    return None


def _ebay_listing(item: Item, *statuses: ListingStatus) -> Listing | None:
    for listing in item.listings:
        if listing.platform == Platform.EBAY and listing.status in statuses:
            return listing
    return None


# eBay item numbers are 9-15 digits. Accept the whole address-bar URL in any of
# its shapes (/itm/123, /itm/some-title/123, ?item=123) or just the number.
_EBAY_ITEM_URL_RE = re.compile(r"/itm/(?:[^/?#]+/)?(\d{9,15})")
_EBAY_ITEM_PARAM_RE = re.compile(r"(?:item|itemId)=(\d{9,15})", re.I)
_EBAY_BARE_ID_RE = re.compile(r"^\s*(\d{9,15})\s*$")


def parse_ebay_listing_id(raw: str) -> str:
    """The item number out of whatever the seller pasted, or ""."""
    value = (raw or "").strip()
    for pattern in (_EBAY_ITEM_URL_RE, _EBAY_ITEM_PARAM_RE, _EBAY_BARE_ID_RE):
        match = pattern.search(value)
        if match:
            return match.group(1)
    return ""


@router.post("/items/{item_id}/ebay/link")
def link_ebay_listing(item_id: int, request: Request,
                      session: Session = Depends(get_session),
                      url: str = Form(""), next: str = Form("")):
    """Record an eBay listing the seller created by hand.

    The app can't always publish for you — eBay restricts listing after a policy
    action, quotas run out — so this is how a listing you made yourself gets
    tracked: cross-delisting when it sells on Vinted, the reconcile that spots
    it ending, price and stock all work off this row."""
    item = _get_item(session, item_id)
    dest = next or f"/items/{item.id}"
    sep = "&" if "?" in dest else "?"
    listing_id = parse_ebay_listing_id(url)
    if not listing_id:
        return RedirectResponse(
            f"{dest}{sep}error=" + quote(
                "Paste the eBay listing link (like "
                "https://www.ebay.co.uk/itm/123456789012) or just the item number."),
            status_code=303)

    domain = "ebay.co.uk" if "EBAY_GB" in (ebay_settings().marketplace_id or "") else "ebay.com"
    clean_url = f"https://www.{domain}/itm/{listing_id}"

    existing = session.scalar(select(Listing).where(
        Listing.platform == Platform.EBAY,
        Listing.platform_listing_id == listing_id,
    ))
    if existing is not None and existing.item_id != item.id:
        other = session.get(Item, existing.item_id)
        return RedirectResponse(
            f"{dest}{sep}error=" + quote(
                f"eBay listing {listing_id} is already recorded against "
                f"{other.sku if other else 'another item'}."),
            status_code=303)

    # Which account is it on? A listing made on a second eBay account is one the
    # app can see but has no authority over — and, crucially, one that will
    # never appear in the connected account's active list. Recording that here
    # is what stops the nightly reconcile deciding it has ended.
    seller, note = "", ""
    try:
        adapter = get_adapter()
        if adapter.auth.connected:
            owner = adapter.listing_owner(listing_id)
            # "ours" is now any account you have connected, not just the default
            connected = ebay_auth.stored_accounts() or [adapter.connected_user_id()]
            if owner["seller"] and owner["seller"] not in connected:
                seller = owner["seller"]
                note = (f" It's on {seller}, which this app isn't connected to — "
                        f"I'll track it, but you'll have to end it there yourself.")
            elif owner["status"] and owner["status"] != "Active":
                note = f" (eBay says it's {owner['status'].lower()}.)"
    except Exception as exc:      # never block recording on a lookup
        note = f" (Couldn't check it with eBay: {str(exc)[:80]})"

    if existing is not None:
        existing.status = ListingStatus.ACTIVE
        existing.ended_at = None
        existing.url = clean_url
        existing.seller_account = seller
        listing = existing
    else:
        listing = Listing(item_id=item.id, platform=Platform.EBAY,
                          platform_listing_id=listing_id, url=clean_url,
                          seller_account=seller, status=ListingStatus.ACTIVE)
        session.add(listing)
    if item.status in NOT_LIVE or item.status == ItemStatus.SOLD:
        item.transition_to(ItemStatus.LISTED)
    log_action(session, "ebay.link", sku=item.sku, platform="ebay",
               detail=f"recorded listing {listing_id} (created by hand"
                      + (f", on {seller}" if seller else "") + ")")
    session.commit()
    return RedirectResponse(
        f"{dest}{sep}msg=" + quote(
            f"eBay listing {listing_id} recorded for {item.sku}.{note}"),
        status_code=303)


@router.post("/items/{item_id}/publish/ebay")
def publish_to_ebay(
    item_id: int,
    session: Session = Depends(get_session),
    category_id: str = Form(""),
    account: str = Form(""),
):
    item = _get_item(session, item_id)
    seller = account_for(item, account)
    if _active_ebay_listing(item, seller):
        return RedirectResponse(
            f"/items/{item.id}?error=" + quote(f"Already listed on {seller}"),
            status_code=303
        )
    cat = category_id.strip() or mapped_category_id(item.category)
    try:
        ref = get_adapter(seller).publish(item, category_id=cat)
    except (EbayError, EbayAuthError) as exc:
        log_action(session, "ebay.publish", sku=item.sku, platform="ebay",
                   result="error", detail=str(exc)[:1000])
        session.commit()
        return RedirectResponse(
            f"/items/{item.id}?error={quote(str(exc)[:300])}", status_code=303
        )

    existing = _ebay_listing(item, ListingStatus.DRAFT)  # promote a draft if any
    if existing is not None:
        existing.seller_account = seller
        existing.platform_listing_id = ref.listing_id
        existing.offer_id = ref.offer_id
        existing.url = ref.url
        existing.status = ListingStatus.ACTIVE
    else:
        # seller_account is not optional: the nightly reconcile checks
        # untagged listings against the DEFAULT account, so an untagged
        # listing published elsewhere reads as gone and gets ended locally
        # while it is still live and selling on eBay
        item.listings.append(Listing(
            platform=Platform.EBAY, seller_account=seller,
            platform_listing_id=ref.listing_id, offer_id=ref.offer_id,
            url=ref.url, status=ListingStatus.ACTIVE,
        ))
    if item.status in NOT_LIVE:
        item.transition_to(ItemStatus.LISTED)
    log_action(session, "ebay.publish", sku=item.sku, platform="ebay",
               detail=f"listing {ref.listing_id}")
    session.commit()
    return RedirectResponse(f"/items/{item.id}?msg=Published to eBay", status_code=303)


@router.post("/items/{item_id}/delist/ebay")
def delist_from_ebay(item_id: int, session: Session = Depends(get_session)):
    item = _get_item(session, item_id)
    listing = _active_ebay_listing(item)
    if listing is None:
        return RedirectResponse(
            f"/items/{item.id}?error=No active eBay listing", status_code=303
        )
    try:
        # a token for one seller can't end another seller's listing
        get_adapter(listing.seller_account).delist(ListingRef(
            platform=Platform.EBAY,
            listing_id=listing.platform_listing_id,
            offer_id=listing.offer_id,
        ))
    except (EbayError, EbayAuthError) as exc:
        log_action(session, "ebay.delist", sku=item.sku, platform="ebay",
                   result="error", detail=str(exc)[:1000])
        session.commit()
        return RedirectResponse(
            f"/items/{item.id}?error={quote(str(exc)[:300])}", status_code=303
        )

    listing.status = ListingStatus.ENDED
    listing.ended_at = utcnow()
    if not any(l.status == ListingStatus.ACTIVE for l in item.listings):
        if item.status == ItemStatus.LISTED:
            item.transition_to(ItemStatus.UNLISTED)
    log_action(session, "ebay.delist", sku=item.sku, platform="ebay",
               detail=f"listing {listing.platform_listing_id}")
    session.commit()
    return RedirectResponse(f"/items/{item.id}?msg=Delisted from eBay", status_code=303)


@router.post("/items/{item_id}/price-drop")
def drop_price(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    pct: str = Form("10"),
):
    """Reduce an item's price by `pct` percent. Pushes the new price to an
    active eBay listing via the safe API; Vinted (browser-only) is flagged for
    a manual edit. Floors at £1."""
    from decimal import Decimal, ROUND_HALF_UP
    from app.notifier import get_notifier

    item = _get_item(session, item_id)
    try:
        factor = Decimal(str(pct)) / Decimal("100")
    except Exception:
        factor = Decimal("0.10")
    factor = min(max(factor, Decimal("0.01")), Decimal("0.90"))

    def _drop(p):
        if p is None:
            return None
        new = (p * (1 - factor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return max(new, Decimal("1.00"))

    old_price = item.price
    item.price = _drop(item.price)
    item.price_ebay = _drop(item.price_ebay)
    item.price_vinted = _drop(item.price_vinted)
    item.price_dropped_at = utcnow()  # starts the 7-day "relist due" clock

    notifier = get_notifier()
    ident = f"{item.custom_sku} / {item.sku}" if item.custom_sku else item.sku
    notes = []

    eb = _active_ebay_listing(item)
    if eb:
        try:
            get_adapter(eb.seller_account).update_price(
                ListingRef(platform=Platform.EBAY,
                           listing_id=eb.platform_listing_id, offer_id=eb.offer_id),
                item.effective_price(Platform.EBAY))
            notes.append("eBay price updated")
        except (EbayError, EbayAuthError) as exc:
            log_action(session, "ebay.price_drop", sku=item.sku, platform="ebay",
                       result="error", detail=str(exc)[:500])
            notes.append("eBay update failed — change it manually")

    vt = next((l for l in item.listings if l.platform == Platform.VINTED
               and l.status == ListingStatus.ACTIVE), None)
    if vt:
        notes.append("edit the Vinted price manually (browser)")

    log_action(session, "item.price_drop", sku=item.sku,
               detail=f"£{old_price} -> £{item.price} (-{int(factor*100)}%)")
    session.commit()
    notifier.send(f"⬇️ Price drop on {item.title} [{ident}]: "
                  f"£{old_price} → £{item.price} (-{int(factor*100)}%). "
                  + ("; ".join(notes) if notes else ""))
    msg = f"Dropped to £{item.price}" + (" — " + "; ".join(notes) if notes else "")
    return RedirectResponse(f"/items/{item.id}?msg={quote(msg)}", status_code=303)


# ---------- items page ----------

@router.get("/ebay/items", response_class=HTMLResponse)
def ebay_items(
    request: Request,
    session: Session = Depends(get_session),
    q: str = "",
    status: str = "",
    account: str = "",
    sort: str = "newest",
):
    """Everything that has ever been on eBay, one row per item.

    Prefers the item's active listing; falls back to its most recent, so an
    ended or sold listing still shows what happened to it."""
    from app.routes.items import SORTS, SORT_OPTIONS, item_matches

    listings = session.scalars(
        select(Listing).where(Listing.platform == Platform.EBAY)
        .order_by(Listing.created_at.desc())
    ).all()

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
        rows.append({
            "item": item,
            "listing": listing,
            "url": listing.url or (f"https://www.{_ebay_domain()}/itm/"
                                   f"{listing.platform_listing_id}"
                                   if listing.platform_listing_id else ""),
            "on_vinted": any(l.platform == Platform.VINTED
                             and l.status == ListingStatus.ACTIVE
                             for l in item.listings),
        })

    total = len(rows)
    if q.strip():
        rows = [r for r in rows if item_matches(r["item"], q)]
    statuses = {s.value for s in ListingStatus}
    if status in statuses:
        rows = [r for r in rows if r["listing"].status.value == status]
    if account:
        rows = [r for r in rows
                if (r["listing"].seller_account or "") == ("" if account == "-"
                                                           else account)]

    sort = sort if sort in SORTS else "newest"
    rows.sort(key=lambda r: SORTS[sort](r["item"]))

    counts: dict[str, int] = {}
    for row in rows:
        key = row["listing"].seller_account or "-"
        counts[key] = counts.get(key, 0) + 1

    return templates.TemplateResponse(request, "ebay_items.html", {
        "rows": rows,
        "q": q,
        "status": status,
        "account": account,
        "sort": sort,
        "shown": len(rows),
        "total": total,
        "statuses": sorted(statuses),
        "sort_options": SORT_OPTIONS,
        "platform_ebay": Platform.EBAY,
        "accounts": ebay_auth.stored_accounts(),
        "default_account": ebay_auth.default_account(),
        "counts": counts,
        "live": sum(1 for r in rows
                    if r["listing"].status == ListingStatus.ACTIVE),
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


def _ebay_domain() -> str:
    return "ebay.co.uk" if "EBAY_GB" in (ebay_settings().marketplace_id or "") \
        else "ebay.com"
