import asyncio
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from starlette.datastructures import UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import media
from app.db import get_session
from app.models import (
    ActionLog,
    Condition,
    InvalidTransition,
    Item,
    ItemStatus,
    Lot,
    Photo,
    Platform,
    generate_sku,
    log_action,
)
from app.templating import templates

router = APIRouter()


def _get_item(session: Session, item_id: int) -> Item:
    item = session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


def _parse_price(value: str, field: str) -> Decimal | None:
    value = value.strip()
    if not value:
        return None
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise HTTPException(status_code=422, detail=f"Invalid {field}: {value!r}")
    if price < 0:
        raise HTTPException(status_code=422, detail=f"{field} cannot be negative")
    return price.quantize(Decimal("0.01"))


def _apply_form(
    item: Item,
    title: str,
    description: str,
    brand: str,
    category: str,
    size: str,
    colour: str,
    condition: str,
    price: str,
    price_ebay: str,
    price_vinted: str,
    quantity: str,
    material: str = "",
    country_of_origin: str = "",
    custom_sku: str = "",
    title_ebay: str = "",
    title_vinted: str = "",
) -> None:
    title = title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="Title is required")
    item.title = title[:100]
    # Per-platform overrides; blank means "use the title above".
    item.title_ebay = title_ebay.strip()[:80]
    item.title_vinted = title_vinted.strip()[:100]
    item.custom_sku = custom_sku.strip()[:60]
    item.description = description.strip()
    item.brand = brand.strip()
    item.category = category.strip()
    item.size = size.strip()
    item.colour = colour.strip()
    item.material = material.strip()[:60]
    item.country_of_origin = country_of_origin.strip()[:60]
    try:
        item.condition = Condition(condition)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid condition: {condition!r}")
    item.price = _parse_price(price, "price") or Decimal("0.00")
    item.price_ebay = _parse_price(price_ebay, "eBay price")
    item.price_vinted = _parse_price(price_vinted, "Vinted price")
    try:
        item.quantity = max(1, int(quantity or "1"))
    except ValueError:
        item.quantity = 1


# ---------- dashboard ----------

def _sold_sort_key(i):
    """Most-recently-sold first; unsold items last."""
    if i.sold_at is None:
        return (1, 0.0)
    dt = i.sold_at if i.sold_at.tzinfo else i.sold_at.replace(tzinfo=timezone.utc)
    return (0, -dt.timestamp())


_DIGITS = re.compile(r"(\d+)")


def _natural(code: str) -> list[tuple]:
    """Split a code so its numbers sort as numbers: H2 before H10, 9 before 74.

    Each chunk becomes (is_text, number, text) so digit and letter chunks stay
    comparable with each other."""
    return [(0, int(chunk), "") if chunk.isdigit() else (1, 0, chunk.lower())
            for chunk in _DIGITS.split(code) if chunk]


def _custom_sku_key(i):
    """Your own code, in natural order. Items without one go last - they'd
    otherwise fill the top of the list with blanks."""
    code = (i.custom_sku or "").strip()
    return (1, []) if not code else (0, _natural(code))


SORTS = {
    "newest": lambda i: (-(i.id or 0),),
    "oldest": lambda i: (i.id or 0,),
    "price_high": lambda i: (-i.price,),
    "price_low": lambda i: (i.price,),
    "days_listed": lambda i: (-(i.days_listed or -1),),
    "sold_recent": _sold_sort_key,
    "title": lambda i: (i.title.lower(),),
    "custom_sku": _custom_sku_key,
}

# sort options offered in the UI (value, label), in display order
SORT_OPTIONS = [
    ("newest", "Newest"), ("oldest", "Oldest"),
    ("price_high", "Price ↑"), ("price_low", "Price ↓"),
    ("days_listed", "Days listed"), ("sold_recent", "Recently sold"),
    ("title", "Title A–Z"), ("custom_sku", "Custom ID"),
]

_SEARCH_FIELDS = ("title", "brand", "sku", "custom_sku", "category", "colour", "material", "size")


def item_matches(item, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    # Match on WORDS in any order: every search term must appear somewhere in the
    # item's fields (so "polo black" finds "Black Polo Shirt"), rather than the
    # whole query having to be one contiguous substring of a single field.
    haystack = " ".join((getattr(item, f) or "") for f in _SEARCH_FIELDS).lower()
    return all(word in haystack for word in q.split())


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    session: Session = Depends(get_session),
    q: str = "",
    status: str = "",
    sort: str = "newest",
    verified: str = "",
    hidden: str = "",
    ready: str = "",
    measure: str = "",
    photos: str = "",
    platform: str = "",
    oos: str = "",
    account: str = "",
    lot: str = "",
):
    """The inventory is one pool across every Vinted account — an item is here
    whichever login it's live on. `account` narrows it to the items on one of
    them: live there OR drafted there, since a draft is work waiting on that
    account. With "none", the ones on no Vinted account at all."""
    all_items = session.scalars(select(Item)).all()

    # stats always reflect the whole inventory, not the filtered view
    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1)
    sold_this_month = [
        i for i in all_items
        if i.status == ItemStatus.SOLD and i.sold_at and i.sold_at >= month_start
    ]
    unsold = [i for i in all_items if i.status != ItemStatus.SOLD]
    stats = {
        "total": len(all_items),
        "active": sum(1 for i in all_items if i.status == ItemStatus.LISTED),
        "sold_month": len(sold_this_month),
        "revenue_month": sum((i.price for i in sold_this_month), Decimal("0")),
        # item-level breakdown
        "items_listed": sum(1 for i in all_items if i.is_listed),
        "items_unlisted": sum(1 for i in unsold if not i.is_listed),
        "items_sold": sum(1 for i in all_items if i.status == ItemStatus.SOLD),
        # unit-level (stock) breakdown
        "units_total": sum(i.quantity for i in all_items),
        "units_sold": sum(i.quantity_sold for i in all_items),
        "units_left": sum(i.remaining for i in unsold),
        # stock-take progress (over unsold items — the ones you should still have)
        "verified": sum(1 for i in unsold if i.verified),
        "to_verify": len(unsold),
        "hidden": sum(1 for i in all_items if i.hidden),
        # live listings per Vinted account — the inventory is the aggregate
        "by_account": _live_by_account(session),
    }

    items = [i for i in all_items if item_matches(i, q)]
    if status in {s.value for s in ItemStatus}:
        items = [i for i in items if i.status.value == status]
    if verified == "yes":
        items = [i for i in items if i.verified]
    elif verified == "no":
        items = [i for i in items if not i.verified]
    if hidden == "yes":
        items = [i for i in items if i.hidden]
    elif hidden == "no":
        items = [i for i in items if not i.hidden]
    # The ready pool is what the listing plan draws from, so "what's left to
    # finish" is a view you want as often as "what's ready to go".
    if ready == "yes":
        items = [i for i in items if i.ready_to_list]
    elif ready == "no":
        items = [i for i in items if not i.ready_to_list]
    # Measurements live only in the free text of the description, so that is
    # the only place to look for them. 63 imported items lost theirs to a
    # one-off "standardise" pass that rebuilt descriptions from the stored
    # fields; this is how you find them to type back in.
    if measure in ("missing", "has"):
        def measured(i):
            return "measurement" in (i.description or "").lower()
        items = [i for i in items if measured(i) == (measure == "has")]
    if photos == "todo":
        items = [i for i in items if i.photos and not i.photos_replaced]
    elif photos == "done":
        items = [i for i in items if i.photos_replaced]
    # which job lot the stock came out of ("none" = not assigned yet)
    if lot == "none":
        items = [i for i in items if i.lot_id is None]
    elif lot.isdigit():
        items = [i for i in items if i.lot_id == int(lot)]

    if platform in ("vinted", "ebay", "on-ebay", "on-vinted", "both",
                    "not-ebay", "not-vinted", "unlisted"):
        def _on(i, p):
            return i.active_listing(p) is not None
        if platform == "vinted":
            items = [i for i in items if _on(i, Platform.VINTED) and not _on(i, Platform.EBAY)]
        elif platform == "ebay":
            items = [i for i in items if _on(i, Platform.EBAY) and not _on(i, Platform.VINTED)]
        elif platform == "on-ebay":  # on eBay, cross-listed or not
            items = [i for i in items if _on(i, Platform.EBAY)]
        elif platform == "on-vinted":  # on Vinted, cross-listed or not
            items = [i for i in items if _on(i, Platform.VINTED)]
        elif platform == "not-ebay":
            items = [i for i in items if i.status != ItemStatus.SOLD and not _on(i, Platform.EBAY)]
        elif platform == "not-vinted":
            items = [i for i in items if i.status != ItemStatus.SOLD and not _on(i, Platform.VINTED)]
        elif platform == "unlisted":  # in stock but not listed anywhere yet
            items = [i for i in items if i.status != ItemStatus.SOLD
                     and not _on(i, Platform.EBAY) and not _on(i, Platform.VINTED)]
        else:  # both
            items = [i for i in items if _on(i, Platform.VINTED) and _on(i, Platform.EBAY)]

    # Which Vinted login an item sits on: live there, or drafted there.
    def _vinted_accounts(item) -> set:
        from app.models import ListingStatus
        return {l.account_id for l in item.listings
                if l.platform == Platform.VINTED
                and l.status in (ListingStatus.ACTIVE, ListingStatus.DRAFT)}

    if account:
        if account == "none":
            items = [i for i in items if not _vinted_accounts(i)]
        elif account.isdigit():
            aid = int(account)
            items = [i for i in items if aid in _vinted_accounts(i)]

    # Unsellable items — sold, or out of stock (remaining <= 0, e.g. a fully-sold
    # multi-qty) — are hidden by default; the toggle reveals them. Skipped when
    # the user explicitly filters to Sold, so that filter still works.
    hide_unsellable = oos != "yes" and status != ItemStatus.SOLD.value
    oos_count = sum(1 for i in items
                    if i.status == ItemStatus.SOLD or i.remaining <= 0)
    if hide_unsellable:
        items = [i for i in items
                 if i.status != ItemStatus.SOLD and i.remaining > 0]
    show_stock_toggle = oos == "yes" or (hide_unsellable and oos_count > 0)

    sort = sort if sort in SORTS else "newest"
    items = sorted(items, key=SORTS[sort])

    # URL that flips the out-of-stock toggle while keeping the other filters
    from urllib.parse import urlencode
    kept = {k: v for k, v in {
        "q": q, "status": status, "sort": sort, "verified": verified,
        "hidden": hidden, "ready": ready, "measure": measure,
        "photos": photos, "platform": platform, "account": account,
    }.items() if v}
    if oos == "yes":
        toggle_oos_url = "/?" + urlencode(kept) if kept else "/"
    else:
        toggle_oos_url = "/?" + urlencode({**kept, "oos": "yes"})

    return templates.TemplateResponse(request, "dashboard.html", {
        "items": items,
        "stats": stats,
        "q": q,
        "status": status,
        "sort": sort,
        "verified": verified,
        "hidden": hidden,
        "ready": ready,
        "measure": measure,
        "photos": photos,
        "platform": platform,
        "account": account,
        "oos": oos,
        "oos_count": oos_count,
        "show_stock_toggle": show_stock_toggle,
        "toggle_oos_url": toggle_oos_url,
        "shown": len(items),
        "statuses": [s.value for s in ItemStatus],
        "sort_options": SORT_OPTIONS,
        "lot": lot,
        "lots": session.scalars(select(Lot).order_by(Lot.name)).all(),
    })


def _live_by_account(session) -> list[dict]:
    """[{label, count}] of items per Vinted account for the inventory header.

    Counts drafts as well as live listings, so the chip matches what clicking
    it shows — a draft is work sitting on that account."""
    from app.accounts import all_accounts
    from app.models import Listing, ListingStatus
    counts: dict[int | None, int] = {}
    seen: set = set()
    for listing in session.scalars(select(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.status.in_((ListingStatus.ACTIVE, ListingStatus.DRAFT)),
    )):
        # one item can hold a draft AND a live listing on the same account
        key = (listing.account_id, listing.item_id)
        if key in seen:
            continue
        seen.add(key)
        counts[listing.account_id] = counts.get(listing.account_id, 0) + 1
    rows = [{"id": a.id, "label": a.label, "count": counts.get(a.id, 0)}
            for a in all_accounts(session)]
    if counts.get(None):
        rows.append({"id": 0, "label": "unassigned", "count": counts[None]})
    return rows


def _days_to_sell(item) -> int | None:
    if item.sold_at is None or item.listed_at is None:
        return None
    a, b = item.listed_at, item.sold_at
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return max(0, (b - a).days)


def _group_performance(sold_items, key):
    """Aggregate sold items by a key (brand/category): count, revenue, avg days."""
    from collections import defaultdict
    groups = defaultdict(lambda: {"count": 0, "revenue": Decimal("0"), "days": []})
    for i in sold_items:
        name = (getattr(i, key) or "").strip() or "(none)"
        g = groups[name]
        g["count"] += 1
        g["revenue"] += i.price
        d = _days_to_sell(i)
        if d is not None:
            g["days"].append(d)
    rows = []
    for name, g in groups.items():
        avg = round(sum(g["days"]) / len(g["days"]), 1) if g["days"] else None
        rows.append({"name": name, "count": g["count"], "revenue": g["revenue"],
                     "avg_days": avg})
    rows.sort(key=lambda r: (r["count"], r["revenue"]), reverse=True)
    return rows


@router.get("/analytics", response_class=HTMLResponse)
def analytics(request: Request, session: Session = Depends(get_session)):
    all_items = session.scalars(select(Item)).all()
    sold = [i for i in all_items if i.status == ItemStatus.SOLD]
    dts = [_days_to_sell(i) for i in sold]
    dts = [d for d in dts if d is not None]

    listed = [i for i in all_items if i.status == ItemStatus.LISTED]
    now = datetime.now(timezone.utc)

    def _age(i):
        return i.days_listed if i.days_listed is not None else -1
    slowest = sorted([i for i in listed], key=_age, reverse=True)[:15]

    headline = {
        "sold_count": len(sold),
        "revenue": sum((i.price for i in sold), Decimal("0")),
        "avg_days": round(sum(dts) / len(dts), 1) if dts else None,
        "median_days": sorted(dts)[len(dts) // 2] if dts else None,
        "dts_sample": len(dts),
        "sell_through": round(100 * len(sold) / len(all_items)) if all_items else 0,
        "avg_price": (sum((i.price for i in sold), Decimal("0")) / len(sold)) if sold else Decimal("0"),
    }
    # accurate sales figures + time-based stats from Vinted's own order history
    from app.models import VintedSale
    from app.vinted_sales import compute_stats
    sales_stats = compute_stats(session.scalars(select(VintedSale)).all())

    return templates.TemplateResponse(request, "analytics.html", {
        "headline": headline,
        "by_brand": _group_performance(sold, "brand")[:12],
        "by_category": _group_performance(sold, "category")[:12],
        "slowest": slowest,
        "sales": sales_stats,
        "msg": request.query_params.get("msg", ""),
    })


@router.post("/analytics/refresh")
def analytics_refresh(account_id: int = Form(0)):
    """Re-import one Vinted account's order history (My Orders → Sold) in the
    background. Orders are per-login, so this reads the account you pick."""
    from urllib.parse import quote

    from app.notifier import get_notifier
    from app.routes.vinted import _ref, _set_state, _spawn

    account = _ref(account_id)
    aid = account.id if account else None
    label = account.label if account else "Vinted"

    def task():
        from app import vinted_sales
        _set_state("sales-import", f"Reading {label} order history…", aid)
        stats = vinted_sales.import_vinted_orders(
            progress=lambda m: _set_state("sales-import", f"Sales: {m}", aid),
            account=account)
        msg = (f"Sales updated [{label}]: {stats['fetched']} orders "
               f"({stats['new']} new, {stats['updated']} updated).")
        _set_state("sales-import", msg, aid)
        get_notifier().send(msg)

    _spawn("sales-import", task, aid)
    return RedirectResponse(
        "/analytics?msg=" + quote("Refreshing sales from Vinted — reload in a moment."),
        status_code=303)


@router.get("/activity", response_class=HTMLResponse)
def activity(request: Request, session: Session = Depends(get_session)):
    entries = session.scalars(
        select(ActionLog).order_by(ActionLog.timestamp.desc()).limit(200)
    ).all()
    return templates.TemplateResponse(request, "activity.html", {"entries": entries})


# ---------- item CRUD ----------

@router.post("/items/ready")
def mark_ready(
    session: Session = Depends(get_session),
    item_ids: list[int] = Form(default=[]),
    ready: str = Form("1"),
    next: str = Form("/"),
):
    """Mark items ready to list — the pool the listing plan draws from.

    Kept separate from status: an item can be unlisted for weeks while the
    photos are still wrong, and only the seller knows when it's finished."""
    wanted = ready not in ("0", "false", "no")
    changed = 0
    for item in session.scalars(select(Item).where(Item.id.in_(item_ids))).all():
        if item.ready_to_list != wanted:
            item.ready_to_list = wanted
            changed += 1
    log_action(session, "item.ready_to_list",
               detail=f"{changed} item(s) marked "
                      f"{'ready to list' if wanted else 'not ready'}")
    session.commit()
    return RedirectResponse(next, status_code=303)


@router.get("/items/new", response_class=HTMLResponse)
def new_item_form(request: Request):
    return templates.TemplateResponse(request, "item_form.html", {"item": None})


@router.get("/items/quick", response_class=HTMLResponse)
def quick_add_form(request: Request):
    return templates.TemplateResponse(request, "quick_add.html", {})


async def _process_uploads(sku: str, files: list) -> list:
    """Read and process uploaded photos CONCURRENTLY. Pillow releases the GIL
    for the heavy decode/resize/encode, so threading genuinely parallelises the
    per-photo work (~2-3x faster for a batch on a multi-core box) instead of
    processing them one at a time and blocking the request. Order is preserved;
    each result is a ProcessedPhoto, or the PhotoError raised for a bad file."""
    async def one(f):
        data = await f.read()
        try:
            return await asyncio.to_thread(media.process_photo, sku, data, f.filename)
        except media.PhotoError as exc:
            return exc
    return await asyncio.gather(*[one(f) for f in files])


@router.post("/items/quick")
async def quick_add(request: Request, session: Session = Depends(get_session)):
    """Streamlined add: upload photos, then paste the AI's response (obtained
    manually in claude.ai) to fill the listing. AI JSON is optional — without it
    you just get a draft with the photos."""
    from app import ai_listing
    form = await request.form()
    files = [f for f in form.getlist("photos") if isinstance(f, UploadFile) and f.filename]
    ai_json = str(form.get("ai_json", "")).strip()
    if not files:
        return RedirectResponse("/items/quick?error=Add+at+least+one+photo",
                                status_code=303)

    item = Item(sku=generate_sku(session), title="New item",
                status=ItemStatus.UNLISTED)
    session.add(item)
    session.flush()
    pos = 0
    for processed in await _process_uploads(item.sku, files[:media.MAX_PHOTOS_PER_ITEM]):
        if isinstance(processed, media.PhotoError):
            continue
        session.add(Photo(item_id=item.id, filename=processed.filename,
                          original_filename=processed.original_filename, position=pos,
                          width=processed.width, height=processed.height))
        pos += 1
    item.photos_updated_at = datetime.now(timezone.utc)
    item.photos_replaced = pos > 0   # these are the seller's own photos
    log_action(session, "item.quick_create", sku=item.sku, detail=f"{pos} photos")
    session.commit()
    session.refresh(item)

    if not item.photos:
        return RedirectResponse(f"/items/{item.id}?error=No+valid+photos+uploaded",
                                status_code=303)
    if not ai_json:
        return RedirectResponse(
            f"/items/{item.id}?msg=Photos+saved+—+fill+in+the+details+or+paste+an+AI+reply+on+this+page.",
            status_code=303)

    measurements = {k: str(form.get(k, "")) for k in
                    ("collar", "shoulder", "pit_to_pit", "sleeve", "length", "waist", "inseam")}
    try:
        attrs = ai_listing.extract_listing(ai_json)
    except ai_listing.AIError:
        return RedirectResponse(
            f"/items/{item.id}?error={quote('Photos saved, but that AI reply was not valid JSON — paste the whole JSON object, or fill the details by hand.')}",
            status_code=303)
    _apply_ai_attrs(session, item, attrs, measurements)
    return RedirectResponse(
        f"/items/{item.id}?msg=Listing+applied+from+your+AI+reply+—+review+and+publish.",
        status_code=303)


@router.post("/items")
def create_item(
    request: Request,
    session: Session = Depends(get_session),
    title: str = Form(""),
    title_ebay: str = Form(""),
    title_vinted: str = Form(""),
    description: str = Form(""),
    brand: str = Form(""),
    category: str = Form(""),
    size: str = Form(""),
    colour: str = Form(""),
    condition: str = Form(Condition.GOOD.value),
    price: str = Form(""),
    price_ebay: str = Form(""),
    price_vinted: str = Form(""),
    quantity: str = Form("1"),
    material: str = Form(""),
    country_of_origin: str = Form(""),
    custom_sku: str = Form(""),
):
    item = Item(sku=generate_sku(session))
    _apply_form(item, title, description, brand, category, size, colour,
                condition, price, price_ebay, price_vinted, quantity,
                material, country_of_origin, custom_sku,
                title_ebay, title_vinted)
    session.add(item)
    log_action(session, "item.create", sku=item.sku, detail=item.title)
    session.commit()
    return RedirectResponse(f"/items/{item.id}", status_code=303)


@router.get("/items/{item_id}", response_class=HTMLResponse)
def item_detail(item_id: int, request: Request, session: Session = Depends(get_session)):
    item = _get_item(session, item_id)
    return templates.TemplateResponse(request, "item_form.html", {"item": item})


@router.post("/items/{item_id}")
def update_item(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    title: str = Form(""),
    title_ebay: str = Form(""),
    title_vinted: str = Form(""),
    description: str = Form(""),
    brand: str = Form(""),
    category: str = Form(""),
    size: str = Form(""),
    colour: str = Form(""),
    condition: str = Form(Condition.GOOD.value),
    price: str = Form(""),
    price_ebay: str = Form(""),
    price_vinted: str = Form(""),
    quantity: str = Form("1"),
    material: str = Form(""),
    country_of_origin: str = Form(""),
    custom_sku: str = Form(""),
):
    item = _get_item(session, item_id)
    _apply_form(item, title, description, brand, category, size, colour,
                condition, price, price_ebay, price_vinted, quantity,
                material, country_of_origin, custom_sku,
                title_ebay, title_vinted)
    log_action(session, "item.update", sku=item.sku)
    session.commit()
    return RedirectResponse(f"/items/{item.id}", status_code=303)


@router.post("/items/{item_id}/delete")
def delete_item(item_id: int, request: Request, session: Session = Depends(get_session),
                next: str = Form("")):
    """Delete an item and its photo files for good.

    Refused while a listing of it actually EXISTS on a platform — deleting it
    here would drop the only record of that listing. Delist (or mark it sold)
    first. The test is the listings themselves, not the item's status: a
    publish the app couldn't confirm leaves an item reading "listed" with no
    listing at all, and that duplicate is precisely what you need to delete.
    From an inventory row (htmx) the row just disappears; the refusal comes
    back as a message with the row left intact."""
    item = _get_item(session, item_id)
    htmx = bool(request.headers.get("HX-Request"))
    if item.on_platform:
        msg = (f"{item.sku} is still listed — delist it (or mark it sold) "
               f"before deleting.")
        if htmx:
            # keep the row, tell the user why nothing happened
            resp = templates.TemplateResponse(request, "partials/item_row.html",
                                              {"item": item})
            resp.headers["HX-Trigger"] = json.dumps({"cl-error": msg})
            return resp
        dest = next or f"/items/{item.id}"
        sep = "&" if "?" in dest else "?"
        return RedirectResponse(f"{dest}{sep}error={quote(msg)}", status_code=303)

    sku, title = item.sku, item.title
    for photo in item.photos:
        media.delete_photo_files(item.sku, photo.filename, photo.original_filename)
    media.delete_item_photo_dir(sku)  # don't leave the empty <sku>/ folder behind
    log_action(session, "item.delete", sku=sku, detail=title)
    session.delete(item)
    session.commit()
    if htmx:
        return HTMLResponse("")  # row removed from the table
    dest = next or "/"
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg=" + quote(f"Deleted {sku} — {title}"),
                            status_code=303)


@router.post("/items/{item_id}/quantity")
def update_quantity(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    quantity: str = Form(...),
):
    item = _get_item(session, item_id)
    try:
        item.quantity = max(0, int(quantity))
    except ValueError:
        raise HTTPException(status_code=422, detail="Quantity must be a whole number")
    # Restock: putting a sold-out item back in stock makes it available again
    # (its listings ended on the sale, so it lands ready to re-list). The lifetime
    # quantity_sold record is kept, not reset.
    if item.quantity > 0 and item.status == ItemStatus.SOLD:
        item.transition_to(ItemStatus.LISTED)
        item.needs_relist = False
    log_action(session, "item.quantity", sku=item.sku, detail=f"qty {item.quantity}")
    from app.sales import push_ebay_quantity
    push_ebay_quantity(session, item)  # keep a live eBay listing's count in step
    session.commit()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "partials/item_row.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/items/{item_id}/custom_sku")
def update_custom_sku(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    custom_sku: str = Form(""),
):
    item = _get_item(session, item_id)
    item.custom_sku = custom_sku.strip()[:60]
    log_action(session, "item.custom_sku", sku=item.sku, detail=item.custom_sku)
    session.commit()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "partials/item_row.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/items/{item_id}/takedown")
def set_takedown(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    reason: str = Form(""),
):
    """Flag (or clear) an item whose listing a platform pulled — e.g. a
    counterfeit takedown. Shows a ⚠ badge in the inventory; a blank reason
    clears it. Does not touch the listings themselves (delist separately)."""
    item = _get_item(session, item_id)
    item.takedown_reason = reason.strip()[:120]
    log_action(session, "item.takedown", sku=item.sku,
               detail=item.takedown_reason or "cleared")
    session.commit()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "partials/item_row.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or f"/items/{item.id}",
                            status_code=303)


@router.post("/items/{item_id}/cost")
def update_cost(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    cost: str = Form(""),
):
    item = _get_item(session, item_id)
    raw = cost.strip().lstrip("£")
    if not raw:
        item.cost = None
    else:
        try:
            item.cost = Decimal(raw).quantize(Decimal("0.01"))
        except InvalidOperation:
            raise HTTPException(status_code=422, detail="Cost must be a number")
        if item.cost < 0:
            raise HTTPException(status_code=422, detail="Cost can't be negative")
    log_action(session, "item.cost", sku=item.sku,
               detail=f"£{item.cost}" if item.cost is not None else "cleared")
    session.commit()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "partials/item_row.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/items/{item_id}/price")
def update_price(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    price: str = Form(""),
):
    """Inline price edit from the inventory table (no need to open the item)."""
    item = _get_item(session, item_id)
    raw = price.strip().lstrip("£")
    try:
        item.price = Decimal(raw or "0").quantize(Decimal("0.01"))
    except InvalidOperation:
        raise HTTPException(status_code=422, detail="Price must be a number")
    if item.price < 0:
        raise HTTPException(status_code=422, detail="Price can't be negative")
    log_action(session, "item.price", sku=item.sku, detail=f"£{item.price}")
    session.commit()
    if request.headers.get("HX-Request"):
        # swap ONLY the price cell — the £0 amber flag clears without moving any
        # other cell or changing the row height.
        return templates.TemplateResponse(request, "partials/price_cell.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/items/{item_id}/verified")
def toggle_verified(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    verified: str = Form(""),
):
    item = _get_item(session, item_id)
    item.verified = verified.lower() in ("1", "true", "on", "yes")
    item.verified_at = datetime.now(timezone.utc) if item.verified else None
    session.commit()
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "partials/item_row.html", {"item": item})
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/items/{item_id}/status")
def change_status(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    status: str = Form(...),
):
    item = _get_item(session, item_id)
    try:
        target = ItemStatus(status)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown status {status!r}")
    try:
        item.transition_to(target)
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=f"Invalid transition: {exc}")
    log_action(session, f"item.status.{target.value}", sku=item.sku)
    session.commit()

    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request, "partials/item_row.html", {"item": item}
        )
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


# ---------- photos ----------

@router.post("/items/{item_id}/photos")
async def upload_photos(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    item = _get_item(session, item_id)
    form = await request.form()
    files = [f for f in form.getlist("photos") if isinstance(f, UploadFile) and f.filename]
    replace = str(form.get("replace", "")).lower() in ("1", "true", "on", "yes")

    # "Replace all": clear the existing set (e.g. low-res Vinted imports) before
    # adding the new photos, so you don't have to delete them one by one.
    if replace and files:
        for old in list(item.photos):
            media.delete_photo_files(item.sku, old.filename, old.original_filename)
            session.delete(old)
        session.flush()
        session.refresh(item)

    existing = len(item.photos)
    if existing + len(files) > media.MAX_PHOTOS_PER_ITEM:
        raise HTTPException(
            status_code=422,
            detail=f"Max {media.MAX_PHOTOS_PER_ITEM} photos per item "
                   f"({existing} already uploaded)",
        )

    warnings: list[str] = []
    position = existing
    for processed in await _process_uploads(item.sku, files):
        if isinstance(processed, media.PhotoError):
            warnings.append(str(processed))
            continue
        session.add(Photo(
            item_id=item.id,
            filename=processed.filename,
            original_filename=processed.original_filename,
            position=position,
            width=processed.width,
            height=processed.height,
        ))
        warnings.extend(processed.warnings)
        position += 1

    added = position - existing
    if added:
        item.photos_replaced = True  # own photos on it now, not just the import
    log_action(session, "photos.upload", sku=item.sku,
               detail=f"{added} added" + (" (replaced set)" if replace else ""))
    if replace:
        saved = f"Replaced — {added} photo{'s' if added != 1 else ''} saved"
    else:
        saved = f"{added} photo{'s' if added != 1 else ''} added"
    return _photo_grid(request, session, item, saved, warnings)


def _download_slug(item: Item) -> str:
    """A filename stem you can recognise in a downloads folder."""
    words = re.sub(r"[^A-Za-z0-9 ]", " ", item.title or "").split()[:5]
    slug = "-".join(w.lower() for w in words)
    code = (item.custom_sku or item.sku or "item").replace("/", "-")
    return re.sub(r"[^A-Za-z0-9._-]", "", f"{code}-{slug}".strip("-"))[:60] or "item"


@router.get("/items/{item_id}/photos.zip")
def download_photos(item_id: int, session: Session = Depends(get_session),
                    size: str = "full"):
    """Every photo of one item, zipped, for listing it by hand on a platform.

    `size=full` (the default) re-encodes each photo from the untouched original
    at the resolution you uploaded — the copies we send to platforms are capped
    (1600px on older items, 2048px now), which throws away most of a phone
    photo. `size=listed` gives those capped copies instead: exactly what the app
    uploaded, useful when you want the listing to match.

    Either way the files carry NO metadata — the originals still hold EXIF, and
    that includes GPS, which has no business going to a marketplace. They're
    numbered in display order, so 01 is the cover photo."""
    item = _get_item(session, item_id)
    if not item.photos:
        raise HTTPException(status_code=404, detail="This item has no photos to download")

    full = size != "listed"
    stem = _download_slug(item)
    buf = io.BytesIO()
    written = 0
    # ZIP_STORED: JPEGs are already compressed, deflating them again just burns
    # CPU for ~1% off the size.
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
        for position, photo in enumerate(item.photos, 1):
            name = f"{position:02d}_{stem}.jpg"
            if full:
                try:
                    archive.writestr(name, media.full_size_jpeg(
                        item.sku, photo.original_filename, photo.filename))
                    written += 1
                    continue
                except media.PhotoError:
                    pass  # fall back to the processed copy rather than skip it
            path = media.item_photo_dir(item.sku) / photo.filename
            if path.exists():
                archive.write(path, arcname=name)
                written += 1
    if not written:
        raise HTTPException(status_code=404, detail="This item has no photo files on disk")

    payload = buf.getvalue()
    log_action(session, "item.photos_download", sku=item.sku,
               detail=f"{written} photo(s) downloaded as a zip "
                      f"({'full size' if full else 'as listed'})")
    session.commit()
    return Response(
        payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{stem}.zip"',
                 "Content-Length": str(len(payload))},
    )


@router.post("/items/{item_id}/photos/clear")
def clear_photos(item_id: int, request: Request, session: Session = Depends(get_session)):
    item = _get_item(session, item_id)
    count = len(item.photos)
    for old in list(item.photos):
        media.delete_photo_files(item.sku, old.filename, old.original_filename)
        session.delete(old)
    log_action(session, "photos.clear", sku=item.sku, detail=f"{count} removed")
    return _photo_grid(request, session, item, "All photos removed")


def _photo_grid(request, session, item, saved: str, warnings=None):
    """Stamp the photo-edit time, commit, and render the grid with a success
    banner — photo changes save on the spot (no 'Save changes' needed)."""
    item.photos_updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(item)
    return templates.TemplateResponse(request, "partials/photo_grid.html",
                                      {"item": item, "photo_saved": saved,
                                       "photo_warnings": warnings or []})


def _renumber(photos: list[Photo]) -> None:
    for idx, photo in enumerate(photos):
        photo.position = idx


@router.post("/items/{item_id}/ai-draft")
def ai_draft(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    collar: str = Form(""),
    shoulder: str = Form(""),
    pit_to_pit: str = Form(""),
    sleeve: str = Form(""),
    length: str = Form(""),
    waist: str = Form(""),
    inseam: str = Form(""),
):
    from app import ai_listing
    item = _get_item(session, item_id)
    if not item.photos:
        return RedirectResponse(f"/items/{item.id}?error=Add+a+photo+first,+then+generate.",
                                status_code=303)
    if not ai_listing.is_configured():
        return RedirectResponse(
            f"/items/{item.id}?error={quote('AI drafting is not set up — install the Claude CLI (Max plan) or set ANTHROPIC_API_KEY in .env.')}",
            status_code=303)

    cover = item.photos[0]
    path = media.item_photo_dir(item.sku) / cover.filename
    try:
        attrs = ai_listing.analyse_photo(path)
    except ai_listing.AIError as exc:
        return RedirectResponse(f"/items/{item.id}?error={quote(str(exc))}", status_code=303)

    measurements = {"collar": collar, "shoulder": shoulder, "pit_to_pit": pit_to_pit,
                    "sleeve": sleeve, "length": length, "waist": waist, "inseam": inseam}
    _apply_ai_attrs(session, item, attrs, measurements)
    return RedirectResponse(f"/items/{item.id}?msg=AI+draft+applied+—+review+and+save.",
                            status_code=303)


@router.post("/items/{item_id}/ai-apply")
def ai_apply(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    ai_json: str = Form(""),
    collar: str = Form(""),
    shoulder: str = Form(""),
    pit_to_pit: str = Form(""),
    sleeve: str = Form(""),
    length: str = Form(""),
    waist: str = Form(""),
    inseam: str = Form(""),
):
    """Apply a listing drafted manually in claude.ai — paste its JSON reply."""
    from app import ai_listing
    item = _get_item(session, item_id)
    try:
        attrs = ai_listing.extract_listing(ai_json)
    except ai_listing.AIError:
        return RedirectResponse(
            f"/items/{item.id}?error={quote('Could not read that as JSON — paste the whole JSON object Claude gave you.')}",
            status_code=303)
    measurements = {"collar": collar, "shoulder": shoulder, "pit_to_pit": pit_to_pit,
                    "sleeve": sleeve, "length": length, "waist": waist, "inseam": inseam}
    _apply_ai_attrs(session, item, attrs, measurements)
    return RedirectResponse(f"/items/{item.id}?msg=Listing+applied+from+claude.ai+—+review+and+save.",
                            status_code=303)


def _apply_ai_attrs(session, item, attrs: dict, measurements: dict) -> None:
    from app import ai_listing
    # A labeled-text reply carries its own written description; a JSON reply
    # doesn't, so we assemble one (folding in measurements).
    if attrs.get("description"):
        # The AI writes its own body but is told never to invent measurements,
        # so the ones typed on the form have to be folded in here. They used to
        # be dropped on the floor whenever the reply carried a description.
        item.description = ai_listing.with_measurements(
            ai_listing.tidy_description(str(attrs["description"])), measurements)
    else:
        item.description = ai_listing.build_description(attrs, measurements)
    if attrs.get("title"):
        item.title = str(attrs["title"])[:100].strip()
    if attrs.get("brand") and not item.brand:
        item.brand = str(attrs["brand"])[:80].strip()
    if attrs.get("colour") and not item.colour:
        item.colour = str(attrs["colour"])[:40].strip()
    if attrs.get("material") and not item.material:
        item.material = str(attrs["material"])[:60].strip()
    if attrs.get("size") and not item.size:
        item.size = str(attrs["size"])[:40].strip()
    if attrs.get("category") and not item.category:
        item.category = str(attrs["category"])[:80].strip()
    cond = _condition_from_ai(attrs.get("condition", ""))
    if cond is not None:
        item.condition = cond
    log_action(session, "ai.draft", sku=item.sku, detail=str(attrs.get("title", ""))[:120])
    session.commit()


def _condition_from_ai(text: str) -> "Condition | None":
    t = (text or "").lower()
    if "tag" in t and "new" in t:
        return Condition.NEW_WITH_TAGS if "with" in t else Condition.NEW_WITHOUT_TAGS
    if "box" in t and "new" in t:
        return Condition.NEW_WITHOUT_TAGS
    if "new" in t:
        return Condition.NEW_WITHOUT_TAGS
    if "excellent" in t:
        return Condition.VERY_GOOD
    if "very good" in t:
        return Condition.VERY_GOOD
    if "good" in t:
        return Condition.GOOD
    if "satisf" in t or "fair" in t:
        return Condition.SATISFACTORY
    return None


@router.post("/items/{item_id}/photos/order")
def reorder_photos(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    order: str = Form(...),
):
    """Persist a new photo order (drag-and-drop). `order` is a comma-separated
    list of photo ids; the first becomes the cover."""
    item = _get_item(session, item_id)
    wanted = [int(x) for x in order.split(",") if x.strip().isdigit()]
    by_id = {p.id: p for p in item.photos}
    ordered = [by_id[i] for i in wanted if i in by_id]
    # append any not mentioned (defensive) so none are lost
    ordered += [p for p in item.photos if p.id not in wanted]
    _renumber(ordered)
    log_action(session, "photos.reorder", sku=item.sku)
    return _photo_grid(request, session, item, "Order saved")


@router.post("/photos/{photo_id}/cover")
def set_cover(photo_id: int, request: Request, session: Session = Depends(get_session)):
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status_code=404)
    item = photo.item
    ordered = [p for p in item.photos if p.id != photo.id]
    ordered.insert(0, photo)
    _renumber(ordered)
    session.commit()
    session.refresh(item)
    return templates.TemplateResponse(request, "partials/photo_grid.html", {"item": item})


@router.post("/photos/{photo_id}/move")
def move_photo(
    photo_id: int,
    request: Request,
    session: Session = Depends(get_session),
    direction: str = Form(...),
):
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status_code=404)
    item = photo.item
    ordered = list(item.photos)
    idx = ordered.index(photo)
    swap = idx - 1 if direction == "up" else idx + 1
    if 0 <= swap < len(ordered):
        ordered[idx], ordered[swap] = ordered[swap], ordered[idx]
        _renumber(ordered)
        session.commit()
    session.refresh(item)
    return templates.TemplateResponse(request, "partials/photo_grid.html", {"item": item})


@router.post("/photos/{photo_id}/delete")
def delete_photo(photo_id: int, request: Request, session: Session = Depends(get_session)):
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status_code=404)
    item = photo.item
    media.delete_photo_files(item.sku, photo.filename, photo.original_filename)
    session.delete(photo)
    session.flush()
    remaining = [p for p in item.photos if p.id != photo_id]
    _renumber(remaining)
    log_action(session, "photos.delete", sku=item.sku)
    return _photo_grid(request, session, item, "Photo deleted")
