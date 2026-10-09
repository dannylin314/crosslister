"""Import active eBay listings into the inventory (Browse API, no browser).

Listings created directly on eBay aren't in the app, so they can't be
crosslisted to Vinted. This pulls the seller's active listings, links the
ones that title-match an existing item (no duplicates), and imports the rest
as new items with photos — after which the normal Vinted + list / + draft
buttons apply to them.

The Browse API takes a client-credentials app token (the user token lacks
buy scopes) and finds the seller's listings with the sellers:{username}
filter; the username is derived from any active listing we already track.
"""
import html as _html
import re
import time

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Condition,
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    NOT_LIVE,
    Platform,
    generate_sku,
    log_action,
)
from app.vinted_import import (
    _download_photos,
    _pick_best_match,
    _title_words,
    condition_from_text,
    default_fetch_bytes,
    parse_price,
)

BROWSE = "/buy/browse/v1"


def _html_to_text(markup: str) -> str:
    """eBay descriptions come back as HTML — fold them to plain text."""
    text = re.sub(r"<\s*(?:br|/p|/div|/li)\s*/?\s*>", "\n", markup or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = _html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _match_existing_item(session: Session, title: str, seller_account: str = ""):
    """An eBay listing that closely matches an item not already live on THIS
    account is the same product listed by hand — link it, don't duplicate.

    Account-aware on purpose: the same product may be up on two seller
    accounts. Skipping any item with a live eBay listing anywhere made the
    import build a second copy of an item it should have linked to."""
    want = _title_words(title)
    if not want:
        return None
    scored = []
    for item in session.scalars(select(Item).where(
            Item.status != ItemStatus.SOLD)).all():
        if any(l.platform == Platform.EBAY
               and l.status in (ListingStatus.ACTIVE, ListingStatus.DRAFT)
               and (l.seller_account or "") == (seller_account or "")
               for l in item.listings):
            continue
        dw = _title_words(item.title)
        if not dw:
            continue
        scored.append((len(want & dw) / max(len(want), len(dw)), want & dw, dw, item))
    return _pick_best_match(scored)


def _aspect(detail: dict, name: str) -> str:
    for a in detail.get("localizedAspects") or []:
        if (a.get("name") or "").lower() == name:
            return (a.get("value") or "").strip()
    return ""


def sync_ebay_listings(session: Session, summaries: list[dict], get_detail,
                       fetch_bytes=default_fetch_bytes,
                       seller_account: str = "") -> dict:
    """Upsert Browse search results. Idempotent: known listing ids are
    skipped, title matches link, the rest import as new items.

    `seller_account` is the eBay account this scrape came from; every listing
    it creates is tagged with it, so a later action reaches for the right
    token and the reconcile knows whose listing it is."""
    stats = {"imported": 0, "linked": 0, "known": 0, "photo_failures": 0}
    for s in summaries:
        legacy = str(s.get("legacyItemId") or "").strip()
        title = (s.get("title") or "").strip()
        if not legacy or not title:
            continue
        url = s.get("itemWebUrl") or f"https://www.ebay.co.uk/itm/{legacy}"

        if session.scalar(select(Listing).where(
                Listing.platform == Platform.EBAY,
                Listing.platform_listing_id == legacy)) is not None:
            stats["known"] += 1
            continue

        matched = _match_existing_item(session, title, seller_account)
        if matched is not None:
            # appended through the relationship, not session.add(item_id=...):
            # the guard above reads item.listings, and a listing added by id
            # stays invisible there until the session reloads - so a second
            # listing in the same run would link to the same item again
            matched.listings.append(Listing(
                platform=Platform.EBAY, platform_listing_id=legacy, offer_id="",
                seller_account=seller_account, url=url,
                status=ListingStatus.ACTIVE))
            if matched.status in NOT_LIVE:
                matched.transition_to(ItemStatus.LISTED)
            stats["linked"] += 1
            log_action(session, "ebay.import_link", sku=matched.sku, platform="ebay",
                       detail=f"linked eBay listing {legacy}")
            continue

        detail = get_detail(legacy) or {}
        price = parse_price(str((detail.get("price") or s.get("price") or {}).get("value", "")))
        avail = (detail.get("estimatedAvailabilities") or [{}])[0]
        qty = int(avail.get("estimatedAvailableQuantity") or 1) or 1
        images = []
        for img in [detail.get("image")] + list(detail.get("additionalImages") or []):
            u = (img or {}).get("imageUrl", "")
            if u and u not in images:
                images.append(u)
        item = Item(
            sku=generate_sku(session),
            title=title[:100],
            brand=_aspect(detail, "brand")[:80],
            size=_aspect(detail, "size")[:40],
            colour=_aspect(detail, "colour")[:40],
            description=_html_to_text(detail.get("description", "")) or title,
            price=price,
            quantity=qty,
            condition=condition_from_text(detail.get("condition", "")) or Condition.GOOD,
            status=ItemStatus.LISTED,
            photos_replaced=True,  # the listing's own photos — never overwrite
        )
        session.add(item)
        session.flush()
        _download_photos(session, item, images, fetch_bytes, stats)
        session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                            platform_listing_id=legacy, offer_id="",
                            seller_account=seller_account,
                            url=url, status=ListingStatus.ACTIVE))
        stats["imported"] += 1
        log_action(session, "ebay.import_item", sku=item.sku, platform="ebay",
                   detail=f"imported eBay listing {legacy}")
    return stats


_ITEM_RE = re.compile(r"<Item>(.*?)</Item>", re.S)


def _fetch_active_listings(auth, base: str, headers: dict, progress=None) -> list[dict]:
    """Authoritative list of the seller's ACTIVE listings via Trading API
    GetMyeBaySelling. The Browse (search) API omits listings that aren't
    publicly indexed, so it under-counts; this returns every active listing."""
    import httpx as _httpx

    client = _httpx.Client(timeout=40)
    out, page = [], 1
    while page <= 60:
        if progress:
            progress(f"fetching active listings… ({len(out)} so far)")
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               '<ActiveList><Include>true</Include>'
               '<Pagination><EntriesPerPage>200</EntriesPerPage>'
               f'<PageNumber>{page}</PageNumber></Pagination>'
               '</ActiveList></GetMyeBaySellingRequest>')
        resp = client.post(f"{base}/ws/api.dll", headers={
            "X-EBAY-API-CALL-NAME": "GetMyeBaySelling",
            "X-EBAY-API-SITEID": "3",
            "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
            "X-EBAY-API-IAF-TOKEN": auth.access_token()}, content=xml)
        if "<ErrorCode>518</ErrorCode>" in resp.text:
            raise RuntimeError(
                "eBay daily call limit reached — try again after it resets "
                "(~midnight US Pacific).")
        active = re.search(r"<ActiveList>(.*?)</ActiveList>", resp.text, re.S)
        block = active.group(1) if active else ""
        for m in _ITEM_RE.finditer(block):
            b = m.group(1)
            iid = re.search(r"<ItemID>(\d+)</ItemID>", b)
            if not iid:
                continue
            title = re.search(r"<Title>(.*?)</Title>", b)
            price = re.search(r"<CurrentPrice[^>]*>([\d.]+)</CurrentPrice>", b)
            out.append({
                "legacyItemId": iid.group(1),
                "title": _html.unescape(title.group(1)) if title else "",
                "price": {"value": price.group(1) if price else "0"},
                "itemWebUrl": f"https://www.ebay.co.uk/itm/{iid.group(1)}",
            })
        total_pages = re.search(r"<TotalNumberOfPages>(\d+)</TotalNumberOfPages>", resp.text)
        if not total_pages or page >= int(total_pages.group(1)):
            break
        page += 1
    return out


def import_ebay_listings(progress=None, account: str = "") -> dict:
    """Fetch one account's active eBay listings and sync them in.

    With no account named, every connected account is imported in turn - a
    listing only ever appears in ITS OWN account's active list, so importing
    one account must never be read as evidence about another's listings."""
    from app.platforms.ebay import auth as ebay_auth

    if not account:
        connected = ebay_auth.stored_accounts()
        if len(connected) > 1:
            totals: dict = {}
            for name in connected:
                if progress:
                    progress(f"{name}: importing…")
                for key, value in import_ebay_listings(progress, account=name).items():
                    totals[key] = totals.get(key, 0) + value if isinstance(value, int) \
                        else value
            return totals
        account = connected[0] if connected else ""

    from app.db import session_scope
    from app.routes.ebay import ebay_settings, get_auth

    settings = ebay_settings()
    auth = get_auth(account)
    base = "https://api.sandbox.ebay.com" if settings.environment == "sandbox" \
        else "https://api.ebay.com"
    browse_headers = {"Authorization": f"Bearer {auth.app_token()}",
                      "X-EBAY-C-MARKETPLACE-ID": settings.marketplace_id}
    client = httpx.Client(timeout=30)

    summaries = _fetch_active_listings(auth, base, browse_headers, progress)

    def get_detail(legacy_id: str) -> dict:
        # full detail (photos/description/aspects) via Browse — app token, its
        # own quota, so it doesn't burn the Trading limit
        time.sleep(0.3)
        try:
            resp = client.get(
                f"{base}{BROWSE}/item/get_item_by_legacy_id?legacy_item_id={legacy_id}",
                headers=browse_headers)
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return {}

    if progress:
        progress(f"syncing {len(summaries)} eBay listings…")
    with session_scope() as s:
        stats = sync_ebay_listings(s, summaries, get_detail, seller_account=account)
        log_action(s, "ebay.import", platform="ebay",
                   detail=f"{account or 'eBay'}: {len(summaries)} active: {stats}")
    return stats
