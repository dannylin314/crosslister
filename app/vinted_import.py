"""Sync scraped Vinted wardrobe data into the local inventory.

Grid import creates an Item + Listing per Vinted listing (cover photo only,
downloaded straight from Vinted's public image CDN — no browser needed).
Full details (description, all photos) are fetched per item, on demand,
before a relist/crosslist via apply_item_details().
"""
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import media
from app.models import (
    Condition,
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    NOT_LIVE,
    Photo,
    Platform,
    generate_sku,
    log_action,
    utcnow,
)

# Trailing "… more" / "... Show more" artifact from Vinted's collapsed
# description widget. Only strip when preceded by an ellipsis or newline so a
# sentence genuinely ending in "more" survives.
_MORE_TAIL_RE = re.compile(r"(?:…|\.{3}|\n)\s*(?:show\s+)?more\s*$", re.IGNORECASE)

_ATTR_LINE_RE = re.compile(
    r"^(brand|size|colou?r|material|condition|category|style)\s*:\s*(.+)$", re.IGNORECASE
)

# Vinted condition wording -> our enum
_CONDITION_TEXT = [
    ("new with tags", Condition.NEW_WITH_TAGS),          # matches "brand new with tags" too
    ("new without tags", Condition.NEW_WITHOUT_TAGS),
    ("very good", Condition.VERY_GOOD),
    ("satisfactory", Condition.SATISFACTORY),
    ("good", Condition.GOOD),
]


# Free-text colour values (often from the description, e.g. "Assorted") mapped
# onto Vinted's colour palette, which has a "Multi" option for mixed colours.
_COLOUR_ALIASES = {
    "assorted": "Multi", "multi": "Multi", "multicolour": "Multi",
    "multicolor": "Multi", "multi-colour": "Multi", "multi colour": "Multi",
    "various": "Multi", "mixed": "Multi", "multiple": "Multi",
}


def vinted_colour(value: str) -> str:
    return _COLOUR_ALIASES.get((value or "").strip().lower(), value)


# Vinted parcel sizes (from the real form): Small = "fit in a large envelope",
# Medium = "fit in a shoebox", Large = "fit in a moving box". Inferred from the
# item category/type; default Medium. Vinted pre-selects Small as recommended.
_PARCEL_SMALL = ("t-shirt", "tshirt", "top", "vest", "underwear", "sock",
                 "shorts", "hat", "cap", "scarf", "belt", "tie", "swimwear",
                 "lingerie", "accessor")
_PARCEL_LARGE = ("coat", "jacket", "bundle", "suit", "boot")


def parcel_size_for(item: "Item") -> str:
    cat = (item.category or "").lower()
    if any(k in cat for k in _PARCEL_LARGE):
        return "Large"
    if any(k in cat for k in _PARCEL_SMALL):
        return "Small"
    return "Medium"


# A line that's just a label with nothing after the colon — bulleted or not —
# is a field the seller left blank (e.g. an unmeasured "* Sleeve:") and renders
# as an empty gap. Bare *section headers* ("Measurements:", "Measurement Guide:",
# "Condition Notes:" …) look the same but legitimately carry their content on the
# following lines, so those must survive.
_SECTION_HEADERS = {
    "measurements", "measurement guide", "condition notes", "notes",
    "description", "size", "hashtags", "category",
}
_EMPTY_FIELD_RE = re.compile(r"^\s*[*\-]?\s*([A-Za-z][A-Za-z0-9 /()&'\-]*?)\s*:\s*$")


# Any "Label: value" line reads as a spec line here — deliberately wider than
# _ATTR_LINE_RE, which only recognises the handful of attributes we import.
# "Style/Model:" and "Fit:" are spec lines to a reader, and treating them as
# prose split the spec block into pieces with blank rows through the middle.
_SPEC_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 /()&'\-]{0,28}:\s*\S")


def _line_kind(line: str) -> str:
    """Which block a line belongs to: spec, bullet, tags or prose."""
    stripped = line.strip()
    if stripped.startswith("#"):
        return "tags"
    if stripped.startswith(("*", "•", "-")):
        return "bullet"
    if _SPEC_LINE_RE.match(stripped):
        return "spec"
    return "prose"


def clean_description(text: str) -> str:
    """Tidy a description into blocks separated by exactly one blank row.

    Strips Vinted's '… more' tail and drops 'Label:' lines left blank. Blank
    rows BETWEEN the spec lines, the bullets and the hashtags are kept — those
    are the ones that make a listing readable — while blank rows inside a block
    (which is how imported descriptions come back, double-spaced throughout)
    are removed."""
    cleaned = _MORE_TAIL_RE.sub("", (text or "").strip()).rstrip()
    kept: list[str] = []
    for line in cleaned.replace("\r\n", "\n").split("\n"):
        m = _EMPTY_FIELD_RE.match(line)
        if m and m.group(1).strip().lower() not in _SECTION_HEADERS:
            continue  # empty field left blank — drop the gap
        if line.strip():
            kept.append(line.rstrip())

    out: list[str] = []
    for line in kept:
        kind = _line_kind(line)
        previous = out[-1] if out else ""
        # A bare "Measurements:" header introduces the block beneath it, so it
        # stays attached to it rather than being cut off by a blank row.
        heading = bool(previous) and _EMPTY_FIELD_RE.match(previous)
        if out and not heading and kind != _line_kind(previous):
            out.append("")            # one blank row where the block changes
        out.append(line)
    return "\n".join(out).strip()


def parse_description_attributes(text: str) -> dict:
    """Many listings (including the user's) carry 'Brand: X / Size: Y' lines in
    the description — a reliable attribute source when the DOM isn't."""
    attrs: dict[str, str] = {}
    for line in (text or "").splitlines():
        match = _ATTR_LINE_RE.match(line.strip())
        if match:
            key = match.group(1).lower().replace("color", "colour")
            attrs.setdefault(key, match.group(2).strip())
    return attrs


def condition_from_text(text: str) -> Condition | None:
    lowered = (text or "").lower()
    for needle, condition in _CONDITION_TEXT:
        if needle in lowered:
            return condition
    return None


def apply_attributes(item: Item, details: dict) -> None:
    """Fill item attributes from the original listing. The Vinted DOM attribute
    rows (details['attributes']) are AUTHORITATIVE and overwrite — they carry
    the true values (colour 'Multi', material 'Cotton') rather than the
    description's free-text ('Assorted'). Description lines only fill gaps."""
    dom = {k.lower().replace("color", "colour"): v
           for k, v in (details.get("attributes") or {}).items()}
    desc = parse_description_attributes(details.get("description", ""))

    # brand: no clean DOM source, so description gap-fill (JSON-LD sets it too)
    if not item.brand and (dom.get("brand") or desc.get("brand")):
        item.brand = (dom.get("brand") or desc["brand"])[:80]
    # size / colour / material: prefer the real Vinted attribute (overwrite),
    # else fall back to the description only when we have nothing.
    if dom.get("size"):
        item.size = dom["size"][:40]
    elif not item.size and desc.get("size"):
        item.size = desc["size"][:40]
    if dom.get("colour"):
        item.colour = dom["colour"][:40]
    elif not item.colour and desc.get("colour"):
        item.colour = desc["colour"][:40]
    if dom.get("material"):
        item.material = dom["material"][:60]
    elif not item.material and desc.get("material"):
        item.material = desc["material"][:60]
    if not item.category:
        item.category = (details.get("category_path") or desc.get("category", ""))[:80]
    # condition: prefer DOM ("New with tags"), else description
    if item.condition in (None, Condition.GOOD):  # GOOD == schema default
        parsed = condition_from_text(dom.get("condition") or desc.get("condition") or "")
        if parsed:
            item.condition = parsed


def parse_price(text: str) -> Decimal:
    cleaned = re.sub(r"[^\d.]", "", str(text).replace(",", ""))
    if not cleaned:
        return Decimal("0.00")
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


# Vinted's image CDN rejects bare clients (all 55 cover downloads 403'd on the
# first real import) — send browser-like headers.
_CDN_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Referer": "https://www.vinted.co.uk/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}


def default_fetch_bytes(url: str) -> bytes:
    resp = httpx.get(url, timeout=30, follow_redirects=True, headers=_CDN_HEADERS)
    resp.raise_for_status()
    return resp.content


# ---- fast, browserless sold-check ----
# Item pages are readable WITHOUT logging in (anonymous HTTP), so sold-status
# can be polled far faster than driving a browser. Risk note: this hits Vinted
# from your IP and can be IP-rate-limited; we pace it and treat the rate-limit
# page as "unknown" (never a false sold). No account session/cookies are sent.
_HTML_HEADERS = dict(_CDN_HEADERS, Accept="text/html,application/xhtml+xml")
_SOLD_MARKER_RE = re.compile(r'data-testid="item-status--content"[^>]*>(.*?)</')


# ---- how long a listing has actually been up ----
# Vinted states it on the item page as a RELATIVE phrase, in the embedded JSON
#   {"type":"text","code":"upload_date","data":{"title":"Uploaded","value":"a week ago"}}
# and again in the rendered details list. There's no absolute timestamp on the
# page, so an age older than a week is approximate — which is still far better
# than our own listed_at, which for an imported item is just "when I imported
# it" and shows every item as brand new.
_UPLOAD_JSON_RE = re.compile(
    r'upload_date".{0,200}?"value"\s*:\s*"([^"]{1,40})"', re.S)
_UPLOAD_DOM_RE = re.compile(
    r'upload_date".{0,600}?</div>\s*<div[^>]*>(.{0,200}?)</div>', re.S)
_TAG_RE = re.compile(r"<[^>]+>")

# unit -> (days per unit, how far the phrase could really be out, in days)
_AGE_UNITS = {
    "second": (0, 1), "minute": (0, 1), "hour": (0, 1),
    "day": (1, 1), "week": (7, 3), "month": (30, 15), "year": (365, 180),
}
# Vinted abbreviates recent times ("37 min ago", "2 h ago") and spells out the
# older ones ("3 weeks ago"). Both forms appear on live pages.
_UNIT_ALIASES = {
    "s": "second", "sec": "second", "secs": "second",
    "m": "minute", "min": "minute", "mins": "minute",
    "h": "hour", "hr": "hour", "hrs": "hour",
    "d": "day",
    "w": "week", "wk": "week", "wks": "week",
    "mo": "month", "mon": "month", "mos": "month", "mths": "month",
    "y": "year", "yr": "year", "yrs": "year",
}
for _unit in _AGE_UNITS:  # "day"/"days", "week"/"weeks", …
    _UNIT_ALIASES[_unit] = _unit
    _UNIT_ALIASES[_unit + "s"] = _unit


def parse_relative_age(value: str) -> tuple[int, int] | None:
    """"3 weeks ago" -> (21 days, +/-3), "37 min ago" -> (0, +/-1). Returns None
    if it isn't a phrase we understand — never a guess, since a wrong age
    silently rewrites history.

    The tolerance matters: "a month ago" means somewhere in 15-45 days, so it
    must not overwrite a date we already know more precisely."""
    text = (value or "").strip().lower()
    if not text:
        return None
    if text in ("just now", "now", "a few seconds ago", "moments ago"):
        return (0, 1)
    if text in ("yesterday",):
        return (1, 1)
    match = re.match(r"(?:(\d+)|an?)\s*([a-z]+)\.?\s+ago", text)
    if not match:
        return None
    unit = _UNIT_ALIASES.get(match.group(2))
    if unit is None:
        return None
    count = int(match.group(1)) if match.group(1) else 1
    per_day, tolerance = _AGE_UNITS[unit]
    return (count * per_day, tolerance)


def upload_age_from_html(html: str) -> tuple[int, int] | None:
    """The listing's age (days, tolerance) off an item page, or None.

    Vinted puts it in the page twice — the embedded JSON and the rendered
    details list — so try each occurrence both ways before giving up."""
    if not html or "upload_date" not in html:
        return None
    for match in re.finditer("upload_date", html):
        window = html[match.start():match.start() + 4000]
        unescaped = window.replace('\\"', '"').replace("\\/", "/")
        found = _UPLOAD_JSON_RE.search(unescaped)
        if found:
            parsed = parse_relative_age(found.group(1))
            if parsed:
                return parsed
        found = _UPLOAD_DOM_RE.search(window)   # rendered details list
        if found:
            parsed = parse_relative_age(_TAG_RE.sub(" ", found.group(1)).strip())
            if parsed:
                return parsed
    return None


def listed_at_from_age(days: int) -> datetime:
    """The date a listing that's `days` old went up (UTC, midnight-free)."""
    return utcnow() - timedelta(days=max(0, int(days)))


def apply_listing_age(session: Session, item: Item, age: tuple[int, int] | None) -> bool:
    """Set an item's listed_at from what Vinted says, when that's better than
    what we have. Returns True if it changed anything.

    Kept only when it disagrees by more than the phrase's own precision — a
    listing we published ourselves has an exact timestamp, and rewriting it
    from "a month ago" would make the Days column worse, not better."""
    if not age:
        return False
    days, tolerance = age
    current = item.listed_at
    if current is not None:
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        known = (utcnow() - current).days
        if abs(known - days) <= tolerance:
            return False  # already within the phrase's precision — leave it
    item.listed_at = listed_at_from_age(days)
    log_action(session, "vinted.listed_at", sku=item.sku, platform="vinted",
               detail=f"listed {days}d ago per Vinted (was "
                      f"{'unset' if current is None else f'{known}d'})")
    return True


# Vinted's 404 page, and the older wordings it has used for a dead listing.
GONE_PHRASES = (
    "page not found", "check the link is correct", "no longer available",
    "isn't available", "is unavailable", "does not exist", "no longer exists",
    "item not found", "has been deleted",
)


def listing_gone_http(url: str, fetch=None) -> bool | None:
    """True = the listing no longer exists, False = it's still up, None = can't
    tell (throttled, blocked, network error).

    Anonymous HTTP, no browser and no rate-limiter slot — cheap enough to check
    before anything that assumes a listing is already deleted."""
    try:
        if fetch is not None:
            status, html = fetch(url)
        else:
            resp = httpx.get(url, timeout=30, follow_redirects=True,
                             headers=_HTML_HEADERS)
            status, html = resp.status_code, resp.text
    except Exception:
        return None
    if status in (404, 410):
        return True
    if status != 200:
        return None                       # 429/5xx: no verdict
    head = (html or "")[:5000].lower()
    if any(phrase in head for phrase in GONE_PHRASES):
        return True
    from app.platforms.vinted.util import looks_like_block_text
    if looks_like_block_text(head) and len(html) < 5000:
        return None                       # bot-wall
    return False if len(html) > 100_000 else None


def check_item_http(url: str, fetch_text=None) -> dict:
    """One anonymous fetch of an item page -> everything it can tell us:
    {"status": 'sold'|'in_progress'|'active'|'unknown', "age": (days, tol)|None}.

    Status and listing age come out of the SAME page, so keeping them in one
    call means refreshing the Days column costs no extra requests on top of the
    sold-poll that already runs."""
    try:
        if fetch_text is not None:
            html = fetch_text(url)
        else:
            resp = httpx.get(url, timeout=30, follow_redirects=True, headers=_HTML_HEADERS)
            if resp.status_code != 200:
                return {"status": "unknown", "age": None}
            html = resp.text
    except Exception:
        return {"status": "unknown", "age": None}
    from app.platforms.vinted.util import looks_like_block_text
    if looks_like_block_text(html[:3000]) and len(html) < 5000:
        # rate-limit / bot-wall page — never infer status OR age from it
        return {"status": "unknown", "age": None}
    hits = [h.lower() for h in _SOLD_MARKER_RE.findall(html)]
    if any("sold" in h for h in hits):
        status = "sold"
    elif any("in progress" in h or "reserved" in h for h in hits):
        status = "in_progress"
    else:
        # marker absent on a full item page = active; guard truncated pages
        status = "active" if len(html) > 20000 else "unknown"
    return {"status": status, "age": upload_age_from_html(html)}


def check_sold_http(url: str, fetch_text=None) -> str:
    """Just the sold status of one item URL (see check_item_http)."""
    return check_item_http(url, fetch_text=fetch_text)["status"]


def _add_photo(session: Session, item: Item, data: bytes, name: str, position: int) -> None:
    processed = media.process_photo(item.sku, data, name)
    session.add(Photo(
        item_id=item.id,
        filename=processed.filename,
        original_filename=processed.original_filename,
        position=position,
        width=processed.width,
        height=processed.height,
    ))


def _has_real_title(title: str) -> bool:
    """A usable title has at least two consecutive letters — filters out junk
    like ', £0.00' scraped from hidden/reserved listings that expose no data."""
    return bool(re.search(r"[A-Za-z]{2,}", title or ""))


def _looks_like_import_blob(title: str) -> bool:
    """Titles that need repairing: alt-text blobs from the pre-details era,
    placeholders, or block-page text that slipped in (e.g. 'You are rate
    limited')."""
    from app.platforms.vinted.util import looks_like_block_text

    return (", brand:" in title or title.startswith("Vinted item")
            or looks_like_block_text(title))


def _sanitize_details(details: dict) -> dict:
    """Refuse details scraped off a throttle/bot-wall page."""
    from app.platforms.vinted.util import looks_like_block_text

    if looks_like_block_text(details.get("title", "")) or looks_like_block_text(
        details.get("description", "")
    ):
        return {}
    if details.get("description"):
        details = dict(details, description=clean_description(details["description"]))
    return details


def _download_photos(session: Session, item: Item, urls: list[str],
                     fetch_bytes, stats: dict) -> None:
    position = len(item.photos)
    for url in urls[: media.MAX_PHOTOS_PER_ITEM - position]:
        try:
            _add_photo(session, item, fetch_bytes(url), f"vinted_{position}.jpg", position)
            position += 1
        except Exception:
            stats["photo_failures"] += 1


def _title_words(t: str) -> set:
    return set(re.sub(r"[^a-z0-9 ]", " ", (t or "").lower()).split())


# What a wardrobe card's alt text tacks onto the end of the real title:
# ", brand: Columbia, size: M, £20.00". Everything from the first of those
# markers on is metadata, not words a human put in the title.
_ALT_TEXT_TAIL = re.compile(
    r",\s*(?:brand:|size:|condition:|\u00a3\s*[\d.,]+).*$", re.I | re.S)


def clean_scraped_title(title: str) -> str:
    """The real title out of a grid card's alt-text blob."""
    return _ALT_TEXT_TAIL.sub("", title or "").strip()


def _match_vinted_draft(session: Session, title: str, account_id: int | None = None):
    """Find the item a just-published Vinted listing was drafted from: an item
    with a pending VINTED draft on this account, not already live on it, whose
    title is a close match.
    Only drafts saved on the SAME account are considered — a draft sitting in
    account A's Vinted drafts is not what account B just published.
    Uses word overlap (the published title often differs slightly from the
    drafted one — dropped measurements, a scraped '£0', etc.). Links only on a
    strong, clearly-best match to avoid mis-linking similar items."""
    # grid scrapes without a detail-fetch give alt-text blobs
    # ("TITLE, brand: X, condition: ..., £20.00"): match on the real title
    title = clean_scraped_title(title)
    want = _title_words(title)
    if not want:
        return None
    scored = []
    for d in session.scalars(select(Listing).where(
            Listing.platform == Platform.VINTED,
            Listing.status == ListingStatus.DRAFT,
            Listing.account_id == account_id)).all():
        item = session.get(Item, d.item_id)
        if item is None:
            continue
        if any(l.platform == Platform.VINTED and l.status == ListingStatus.ACTIVE
               and l.account_id == account_id for l in item.listings):
            # Already live ON THIS ACCOUNT, so this listing isn't that draft.
            # Being live on a DIFFERENT account is normal and must not disqualify
            # it: skipping those made the import create a second, thin copy of
            # the item instead of linking the draft it had just published.
            continue
        dw = _title_words(item.title)
        if not dw:
            continue
        overlap = len(want & dw) / max(len(want), len(dw))
        scored.append((overlap, want & dw, dw, (item, d)))
    return _pick_best_match(scored)


def _pick_best_match(scored):
    """[(overlap, shared_words, cand_words, payload)] -> winner payload, or None.

    Floor of 0.6. The tricky case is near-twins — items alike but for the
    size or colour ("... White Size L" vs "... Light Blue Size S"): the extra
    descriptive words in a published title keep even the RIGHT match below an
    exact 1.0, while a twin sits within a flat score margin. So instead of a
    blanket margin we resolve near-ties by DOMINANCE: the winner is accepted
    only if every close rival shares a strict subset of the winner's matched
    words (the winner matches everything they do, plus the distinguishing
    word — 'white', 'L'). A rival that shares a word the winner lacks is
    genuinely ambiguous → abstain. EXCEPT: a rival with the exact same title
    as the winner is an interchangeable duplicate (two identical cards) — link
    one; a later listing links the other once this one is consumed."""
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored or scored[0][0] < 0.6:
        return None
    best_overlap, best_shared, best_words, best_payload = scored[0]
    for overlap, shared, words, _payload in scored[1:]:
        if best_overlap - overlap >= 0.15:
            break  # clearly ahead of every remaining rival
        if shared < best_shared:
            continue  # dominated by the winner
        if words == best_words:
            continue  # identical-title duplicate — interchangeable, link one
        return None  # shares a distinguishing word the winner lacks -> ambiguous
    return best_payload


def _match_relisted_item(session: Session, title: str):
    """Find the item a manually-relisted Vinted listing belongs to: an item
    with stock left and previous Vinted listings but no live/draft one, whose
    title is a close match. Without this, a listing the seller (re)publishes
    by hand — or finishes after an unconfirmed auto-relist — imports as a
    duplicate item."""
    title = clean_scraped_title(title)
    want = _title_words(title)
    if not want:
        return None
    scored = []
    for item in session.scalars(select(Item).where(
            Item.status.in_((ItemStatus.LISTED, ItemStatus.UNLISTED,
                             ItemStatus.DELISTED)))).all():
        vints = [l for l in item.listings if l.platform == Platform.VINTED]
        if not vints or any(l.status in (ListingStatus.ACTIVE, ListingStatus.DRAFT)
                            for l in vints):
            continue
        if item.remaining <= 0:
            continue
        dw = _title_words(item.title)
        if not dw:
            continue
        scored.append((len(want & dw) / max(len(want), len(dw)), want & dw, dw, item))
    return _pick_best_match(scored)


def sync_wardrobe(session: Session, raw_items: list[dict], fetch_bytes=default_fetch_bytes,
                  ebay_delist=None, account_id: int | None = None) -> dict:
    """Upsert scraped entries (grid data + per-item details). Idempotent, and
    re-imports repair earlier thin imports: fill zero prices, replace alt-text
    blob titles, backfill description/photos.

    `account_id` is the Vinted account the scrape came from: new listings are
    tagged with it, and the deletion reconcile only ever looks at THAT account's
    listings — importing one wardrobe must never end another account's live
    listings just because they weren't in this scrape."""
    stats = {"imported": 0, "updated": 0, "marked_sold": 0, "repaired": 0,
             "photo_failures": 0, "skipped": 0, "removed": 0}

    scraped_ids = {str(r.get("id", "")).strip() for r in raw_items if r.get("id")}

    for raw in raw_items:
        listing_id = str(raw.get("id", "")).strip()
        if not listing_id:
            continue
        details = _sanitize_details(raw.get("details") or {})
        # The item PAGE is more reliable than the profile grid — a just-sold item
        # can still look active on the grid. Trust either source.
        is_sold = bool(raw.get("sold")) or bool(details.get("sold"))
        is_hidden = bool(raw.get("hidden")) or bool(details.get("hidden"))
        is_draft = bool(raw.get("draft")) or bool(details.get("draft"))
        is_review = bool(raw.get("in_review")) or bool(details.get("in_review"))
        title = (details.get("title") or raw.get("title")
                 or f"Vinted item {listing_id}")[:100].strip()
        # the scraped title with no placeholder fallback - what the matchers
        # compare against. Computed here because the draft branch below needs
        # it too, not just the publish path further down.
        real_title = (details.get("title") or raw.get("title") or "").strip()
        price = parse_price(details.get("price") or raw.get("price", ""))
        photo_urls = details.get("photo_urls") or ([raw["img"]] if raw.get("img") else [])

        if is_draft:
            # An unpublished draft. Record its id against the marker we already
            # hold (so publishing it later links cleanly) but never let it read
            # as live: it can't be seen or bought.
            existing = session.scalar(select(Listing).where(
                Listing.platform == Platform.VINTED,
                Listing.platform_listing_id == listing_id,
            ))
            if existing is not None:
                if existing.status == ListingStatus.ACTIVE:
                    existing.status = ListingStatus.DRAFT
                    stats["updated"] += 1
            else:
                drafted = _match_vinted_draft(session, real_title, account_id)
                if drafted is not None:
                    _, marker = drafted
                    marker.platform_listing_id = listing_id
                    marker.account_id = account_id
                    marker.url = raw.get("url", "")
                    stats["updated"] += 1
            stats["skipped"] += 1
            continue

        listing = session.scalar(select(Listing).where(
            Listing.platform == Platform.VINTED,
            Listing.platform_listing_id == listing_id,
        ))
        if listing is not None:
            stats["updated"] += 1
            if listing.account_id is None:
                listing.account_id = account_id  # adopt on the first tagged import
            if is_sold and listing.status == ListingStatus.ACTIVE:
                # Route through process_sale so an import-detected sale still
                # pings Discord, cross-delists eBay and decrements stock — same
                # as the background poll (this was silently marking sold before).
                from app.sales import process_sale
                if process_sale(session, Platform.VINTED, listing_id,
                                ebay_delist=ebay_delist):
                    stats["marked_sold"] += 1

            # repair pass for items imported before detail fetching existed
            item = session.get(Item, listing.item_id)
            if item is not None:
                item.hidden = is_hidden       # reflect current wardrobe visibility
                item.in_review = is_review    # Vinted vetting before it goes live
                item.sync_vinted_flags()      # ...unless nothing of ours is live
                repaired = False
                if item.price == 0 and price > 0:
                    item.price = price
                    repaired = True
                if details.get("title") and _looks_like_import_blob(item.title):
                    item.title = details["title"][:100].strip()
                    repaired = True
                if details.get("brand") and not item.brand:
                    item.brand = details["brand"][:80]
                    repaired = True
                if details.get("description") and not item.description:
                    item.description = details["description"]
                    repaired = True
                if details:
                    apply_attributes(item, details)
                if item.description and _MORE_TAIL_RE.search(item.description):
                    item.description = clean_description(item.description)
                    repaired = True
                if (not item.photos_replaced and len(item.photos) <= 1
                        and len(photo_urls) > len(item.photos)):
                    for old in list(item.photos):
                        media.delete_photo_files(item.sku, old.filename,
                                                 old.original_filename)
                        session.delete(old)
                    session.flush()
                    _download_photos(session, item, photo_urls, fetch_bytes, stats)
                    repaired = True
                if repaired:
                    stats["repaired"] += 1
            continue

        # Skip creating a brand-new item that has no usable data at all — a
        # hidden/reserved/removed listing that scrapes as junk (no real title
        # AND no photos). Existing items are left untouched above.
        if not _has_real_title(real_title) and not photo_urls:
            stats["skipped"] = stats.get("skipped", 0) + 1
            log_action(session, "vinted.import_skip", platform="vinted",
                       detail=f"listing {listing_id}: no usable data")
            continue

        # A published Vinted DRAFT re-appears as a new listing id — attach it to
        # the item it was drafted from (matched by title) instead of duplicating.
        drafted = _match_vinted_draft(session, real_title, account_id)
        if drafted is not None:
            item, draft_listing = drafted
            draft_listing.platform_listing_id = listing_id
            draft_listing.account_id = account_id
            draft_listing.url = raw.get("url", "")
            draft_listing.status = ListingStatus.SOLD if is_sold else ListingStatus.ACTIVE
            # drafts are saved without a price (it's set at publish time on
            # Vinted), so adopt the published listing's price
            if item.price == 0 and price > 0:
                item.price = price
            if item.status in NOT_LIVE and not is_sold:
                item.transition_to(ItemStatus.LISTED)
            stats["updated"] += 1
            log_action(session, "vinted.draft_published", sku=item.sku, platform="vinted",
                       detail=f"linked published draft -> listing {listing_id}")
            continue

        # A manual relist (or one finished by hand after an unconfirmed
        # auto-relist) — attach the new listing to the item it restocks.
        relisted = _match_relisted_item(session, real_title)
        if relisted is not None:
            item = relisted
            session.add(Listing(
                item_id=item.id, platform=Platform.VINTED, account_id=account_id,
                platform_listing_id=listing_id, url=raw.get("url", ""),
                status=ListingStatus.SOLD if is_sold else ListingStatus.ACTIVE))
            if item.price == 0 and price > 0:
                item.price = price
            item.needs_relist = False
            if item.status == ItemStatus.DELISTED and not is_sold:
                item.transition_to(ItemStatus.LISTED)
            stats["updated"] += 1
            log_action(session, "vinted.relist_linked", sku=item.sku, platform="vinted",
                       detail=f"linked relisted item -> listing {listing_id}")
            continue

        item = Item(
            sku=generate_sku(session),
            title=title,
            brand=(details.get("brand") or "")[:80],
            description=details.get("description", ""),
            price=price,
            status=ItemStatus.SOLD if is_sold else ItemStatus.LISTED,
            listed_at=None if is_sold else utcnow(),
            sold_at=utcnow() if is_sold else None,
            hidden=is_hidden,
            in_review=is_review,
        )
        if details:
            apply_attributes(item, details)
        session.add(item)
        session.flush()

        _download_photos(session, item, photo_urls, fetch_bytes, stats)

        session.add(Listing(
            item_id=item.id,
            platform=Platform.VINTED,
            account_id=account_id,
            platform_listing_id=listing_id,
            url=raw.get("url", ""),
            status=ListingStatus.SOLD if is_sold else ListingStatus.ACTIVE,
        ))
        log_action(session, "vinted.import_item", sku=item.sku, platform="vinted",
                   detail=f"listing {listing_id}" + (" (sold)" if is_sold else ""))
        stats["imported"] += 1

    # Reconcile deletions: your profile grid shows active AND sold items, so any
    # active Vinted listing missing from a successful scrape was deleted/removed
    # on Vinted (hidden items still appear here, so they're safe). Guard on a
    # non-empty scrape so a blocked/failed import never mass-delists. Scoped to
    # the account that was scraped — other accounts' listings aren't in this
    # wardrobe and are none of its business.
    if scraped_ids:
        stats["removed"] = _reconcile_removed(session, scraped_ids, account_id)

    return stats


def _reconcile_removed(session: Session, scraped_ids: set[str],
                       account_id: int | None = None) -> int:
    """Mark this account's active Vinted listings that are absent from its
    wardrobe scrape as ended, and delist their items (unless still active on
    another platform — or on another Vinted account)."""
    active = session.scalars(select(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.status == ListingStatus.ACTIVE,
        Listing.account_id == account_id,
    )).all()
    missing = [l for l in active if l.platform_listing_id not in scraped_ids]

    # Seen again: forget any earlier absence.
    for listing in active:
        if listing.platform_listing_id in scraped_ids and listing.missing_since:
            listing.missing_since = None

    # Blast-radius guard: a stalled/partial scroll can drop items off the grid.
    # If an implausibly large share is "missing", assume a bad scrape and skip
    # rather than mass-delist — the next clean import will reconcile properly.
    if missing and len(missing) > max(5, len(active) // 4):
        log_action(session, "vinted.reconcile_skip", platform="vinted",
                   detail=f"{len(missing)}/{len(active)} active listings missing "
                          f"— likely a partial scrape; skipped delisting")
        return 0

    # Two strikes. A listing absent for the first time is noted, not ended:
    # a hidden or restricted account drops its listings off the wardrobe, and
    # they come back. Absent again on a later scrape and it really is gone.
    first_time = [l for l in missing if l.missing_since is None]
    for listing in first_time:
        listing.missing_since = utcnow()
    if first_time:
        log_action(session, "vinted.reconcile_wait", platform="vinted",
                   detail=f"{len(first_time)} listing(s) missing from the wardrobe "
                          f"— waiting for a second scrape before ending them")

    removed = 0
    for listing in [l for l in missing if l.missing_since is not None
                    and l not in first_time]:
        listing.status = ListingStatus.ENDED
        listing.ended_at = utcnow()
        item = session.get(Item, listing.item_id)
        if item is not None:
            item.sync_vinted_flags()
        if item is not None and item.status == ItemStatus.LISTED and not any(
            l.id != listing.id and l.status == ListingStatus.ACTIVE
            for l in item.listings
        ):
            item.transition_to(ItemStatus.UNLISTED)
        log_action(session, "vinted.removed", sku=item.sku if item else "",
                   platform="vinted",
                   detail=f"listing {listing.platform_listing_id} gone from wardrobe")
        removed += 1
    return removed


def mark_vinted_sold(session: Session, item: Item) -> bool:
    """Mark the item's active Vinted listing as sold. Multi-quantity aware:
    each unit sold increments quantity_sold; the item only becomes SOLD when
    stock hits zero, otherwise it stays LISTED and is flagged for relisting
    (same rule as sales.process_sale). Returns True if something changed."""
    if item.status == ItemStatus.SOLD:
        return False
    # ONE listing sold, so one unit. This used to loop every active Vinted
    # listing and decrement per listing: an item live on two accounts lost two
    # units for a single sale, and the other account's listing was marked sold
    # while it was still live on Vinted.
    live = [l for l in item.listings
            if l.platform == Platform.VINTED and l.status == ListingStatus.ACTIVE]
    if not live:
        return False
    # the newest is the one the refresh just read (it follows _latest_vinted_url)
    listing = sorted(live, key=lambda l: l.id)[-1]
    listing.status = ListingStatus.SOLD
    listing.ended_at = utcnow()
    item.quantity_sold += 1                             # lifetime record
    item.quantity = max(0, (item.quantity or 0) - 1)    # available stock -1
    item.sync_vinted_flags()  # nothing live on Vinted -> not hidden/in review
    if item.remaining <= 0:
        item.transition_to(ItemStatus.SOLD)
    else:
        item.needs_relist = True  # stock remains — relist the next unit
    log_action(session, "vinted.sold", sku=item.sku, platform="vinted",
               detail=f"detected sold; {item.remaining} left")
    return True


def refresh_item_from_details(session: Session, item: Item, details: dict,
                              fetch_bytes=default_fetch_bytes) -> dict:
    """Force-rebuild an item from its Vinted page: replace the ENTIRE photo set
    (fixes polluted sets, e.g. an avatar that slipped in), fill data gaps, and
    detect whether the listing has since sold. Returns
    {'photos': int, 'sold': bool}."""
    details = _sanitize_details(details)
    photo_urls = details.get("photo_urls") or []
    stats = {"photo_failures": 0}

    sold_detected = bool(details.get("sold")) and mark_vinted_sold(session, item)
    if "hidden" in details:
        item.hidden = bool(details.get("hidden"))
    if "in_review" in details:
        item.in_review = bool(details.get("in_review"))

    if photo_urls and not item.photos_replaced:
        for old in list(item.photos):
            media.delete_photo_files(item.sku, old.filename, old.original_filename)
            session.delete(old)
        session.flush()
        session.refresh(item)
        _download_photos(session, item, photo_urls, fetch_bytes, stats)

    # a force-refresh treats the live page as the truth: title, description
    # and price all follow the listing (details are already sanitized — a
    # block/throttle page comes back as {} and changes nothing)
    if details.get("title") and _has_real_title(details["title"]):
        item.title = details["title"][:100].strip()
    if details.get("description"):
        item.description = details["description"]
    if item.description and _MORE_TAIL_RE.search(item.description):
        item.description = clean_description(item.description)
    if details.get("brand") and not item.brand:
        item.brand = details["brand"][:80]
    if details:
        apply_attributes(item, details)
    price = parse_price(details.get("price", ""))
    if price > 0:
        item.price = price

    photos = len(photo_urls) - stats["photo_failures"]
    log_action(session, "vinted.refresh_item", sku=item.sku, platform="vinted",
               detail=f"{photos} photos ({stats['photo_failures']} failed)"
                      + (", detected SOLD" if sold_detected else ""))
    return {"photos": photos, "sold": sold_detected}


def needs_details(item: Item) -> bool:
    """Imported items carry only a grid thumbnail; fetch the real thing before
    relisting/crosslisting."""
    return not item.description or len(item.photos) <= 1


def apply_item_details(session: Session, item: Item, details: dict,
                       fetch_bytes=default_fetch_bytes) -> None:
    details = _sanitize_details(details)
    if details.get("description") and not item.description:
        item.description = details["description"]
    if details:
        apply_attributes(item, details)

    photo_urls = details.get("photo_urls") or []
    if photo_urls and len(item.photos) <= 1 and not item.photos_replaced:
        # Replace the low-res grid thumbnail with the full photo set.
        for old in list(item.photos):
            media.delete_photo_files(item.sku, old.filename, old.original_filename)
            session.delete(old)
        session.flush()
        position = 0
        for url in photo_urls[: media.MAX_PHOTOS_PER_ITEM]:
            try:
                _add_photo(session, item, fetch_bytes(url), f"vinted_{position}.jpg", position)
                position += 1
            except Exception:
                continue
    log_action(session, "vinted.fetch_details", sku=item.sku, platform="vinted",
               detail=f"{len(photo_urls)} photos")
