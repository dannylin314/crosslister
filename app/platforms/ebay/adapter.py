"""eBay Sell API adapter: Inventory (publish/delist/price), Fulfillment (sales),
Trading API UploadSiteHostedPictures for photo hosting (EPS URLs)."""
import html as _html
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal

import httpx

logger = logging.getLogger(__name__)

from app import paths
from app.config import EbaySettings
from app.models import Condition, Item, Platform
from app.platforms.base import ListingRef, PlatformAdapter, SaleEvent
from app.platforms.ebay.auth import EbayAuth

# Inventory API condition enums, mapped from our internal conditions.
# Every used grade maps to USED_EXCELLENT (condition id 3000, shown as
# "Pre-owned"): clothing categories reject the graded used ids
# (USED_VERY_GOOD/USED_GOOD -> 25021 "condition id is invalid for the
# selected primary category"), and 3000 is accepted everywhere we list.
CONDITION_MAP = {
    Condition.NEW_WITH_TAGS: "NEW",
    Condition.NEW_WITHOUT_TAGS: "NEW_OTHER",
    Condition.VERY_GOOD: "USED_EXCELLENT",
    Condition.GOOD: "USED_EXCELLENT",
    Condition.SATISFACTORY: "USED_EXCELLENT",
}

# Categories whose condition vocabulary differs from ours, mapped to a value
# the Inventory API will actually accept.
#
# Trading cards (183454 and friends) are NOT in here on purpose. eBay wants
# condition 4000 "Ungraded" there and rejects 3000 with error 25059 — but the
# Inventory API's condition enum has no UNGRADED value, and sending it fails
# earlier still with "Could not serialize field [condition]". Cards can't be
# published through this API at all; they need the Trading API (AddItem takes
# a numeric ConditionID) or listing by hand.
CATEGORY_CONDITIONS: dict[str, str] = {}

EBAY_TITLE_LIMIT = 80
SITE_ID_UK = "3"


def _first(pattern: str, text: str) -> str:
    """First regex capture group in text, or '' — for scraping Trading XML."""
    m = re.search(pattern, text, re.S)
    return m.group(1) if m else ""


def _norm(s: str) -> str:
    """Lowercase, strip accents and normalise quotes, so matching an item's text
    against eBay's allowed values is accent-insensitive: 'Pokemon TCG' in a title
    matches the allowed value 'Pokémon TCG'."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.lower().replace("’", "'").replace("‘", "'")


# Neutral values eBay allows for a required aspect we genuinely can't determine —
# far better than blindly taking the first alphabetical option (e.g. a stoneless
# necklace getting Main Stone="Agate"). Preferred, in order, before allowed[0].
_NEUTRAL_VALUES = (
    "no stone", "none", "not specified", "unspecified", "not applicable",
    "n/a", "na", "unbranded", "does not apply", "unknown", "other",
)


class EbayError(Exception):
    pass


class EbayQuotaError(EbayError):
    """eBay's daily call-usage limit was hit (Trading API error 518). A bulk
    run should stop and resume after the limit resets (~00:00 US Pacific)."""


class EbayListingBlocked(EbayError):
    """eBay has restricted the ACCOUNT from listing (a policy action, surfaced
    as errorId 25019). Every publish fails identically until it lifts, so a
    bulk run must stop dead rather than keep firing rejected listing attempts
    at an account that's already been actioned."""


def listing_block_message(body: str) -> str:
    """The human part of an eBay account-level listing restriction, or "" if
    this error isn't one. eBay buries the sentence in an HTML-laden parameter
    value inside the error JSON, so parse it out and strip the markup."""
    lowered = (body or "").lower()
    if not any(phrase in lowered for phrase in (
            "restricted your ability to list",
            "suspended your ability to list",
            "restricted your selling privileges")):
        return ""

    def _looks_like_it(value: str) -> bool:
        low = value.lower()
        return ("ability to list" in low or "selling privileges" in low)

    text = ""
    try:  # the REST errors are JSON — read it rather than guess at quoting
        for err in (json.loads(body).get("errors") or []):
            for param in (err.get("parameters") or []):
                value = str(param.get("value", ""))
                if _looks_like_it(value):
                    text = value
                    break
            if not text and _looks_like_it(str(err.get("message", ""))):
                text = str(err["message"])
            if text:
                break
    except (ValueError, TypeError, AttributeError):
        pass
    if not text:
        # non-JSON: Trading API XML, or a body truncated mid-object. Pull the
        # value out by hand, tolerating the backslash-escaped quotes eBay's
        # embedded HTML is full of.
        match = re.search(r'"value"\s*:\s*"((?:\\.|[^"\\])*)"?', body, re.I | re.S)
        if match and _looks_like_it(match.group(1)):
            text = match.group(1).replace('\\"', '"').replace("\\n", " ")
    if not text:
        text = body

    text = re.sub(r"<[^>]*>?", " ", text)        # <br />, <font ...>, truncated tags
    text = _html.unescape(text)
    text = re.sub(r"\{[a-z0-9-]+\}", "", text)   # eBay's trace id
    return " ".join(text.split())[:400]


# eBay clothing categories require a Department item-specific (SELECTION_ONLY).
# Derive it from the first segment of the Vinted category path.
_DEPARTMENT_MAP = {
    "men": "Men",
    "women": "Women",
    "unisex": "Unisex Adults",
    "kids": "Kids",
    "boys": "Boys",
    "girls": "Girls",
}


def department_for(item: Item) -> str | None:
    first = (item.category or "").split(">")[0].strip().lower()
    for key, value in _DEPARTMENT_MAP.items():
        if first.startswith(key):
            return value
    return None


def to_ebay_html(text: str) -> str:
    """eBay renders the description as HTML, so plain-text line breaks collapse.
    Escape HTML, then turn blank lines into paragraph spacing and single
    newlines into <br> so the listing reads the way it was typed."""
    # quote=False: apostrophes/quotes are fine in HTML text, and eBay shows
    # &#x27; entities literally in its plain-text summary views
    escaped = _html.escape((text or "").strip(), quote=False)
    # normalise Windows/Mac newlines, collapse 3+ blanks to a paragraph break
    escaped = escaped.replace("\r\n", "\n").replace("\r", "\n")
    escaped = re.sub(r"\n{2,}", "<br><br>", escaped)
    return escaped.replace("\n", "<br>")


def country_of_origin_for(item: Item) -> str:
    """eBay's 'Country/Region of Manufacture'. Uses the per-item value if set,
    else the neutral 'Unknown' (a value eBay accepts) — we don't guess a country
    from the brand, since the same brand is made in many places."""
    return (item.country_of_origin or "").strip() or "Unknown"


def _clean_shoe_size(size: str) -> str:
    """eBay's 'UK Shoe Size' wants just the number, e.g. '12' or '11.5'."""
    match = re.search(r"\d+(?:\.5|\.0)?", (size or "").replace("UK", ""))
    return match.group(0).replace(".0", "") if match else (size or "")


# Gimmick/filler words that Cassini ignores or penalises in titles — stripped so
# every one of the 80 characters carries a real search keyword instead.
_TITLE_JUNK = re.compile(
    r"\b(l@@k+|look+|wow+|hot|must[\s-]?see|nr|n/r|cheap|bargain|"
    r"free\s?p&?p|free\s?post(age)?|selling\s?fast|grab|snap)\b", re.I)


def _clean_title(text: str) -> str:
    """Strip emoji/gimmick noise and collapse whitespace so the title is clean,
    keyword-dense keywords only (Cassini indexes the title heavily). Curly
    quotes are normalised to straight so brand/spec matching is consistent."""
    t = "".join(ch for ch in (text or "") if ch.isprintable())
    t = t.replace("’", "'").replace("‘", "'").replace(
        "“", '"').replace("”", '"')
    t = _TITLE_JUNK.sub(" ", t)
    t = re.sub(r"[!*]{2,}", " ", t)            # !!! / *** gimmick punctuation
    t = re.sub(r"\s+", " ", t)
    return t.strip(" -|,·")


def _truncate_title(text: str, limit: int = EBAY_TITLE_LIMIT) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # don't slice mid-word when there's an earlier space to fall back to
    if " " in cut and not text[limit].isspace():
        cut = cut[:cut.rfind(" ")]
    return cut.strip()


def seo_title(item: Item) -> str:
    """A Cassini-optimised eBay title: brand first (the strongest keyword),
    then the descriptive title, then high-value specifics buyers search on
    (colour, material, size) appended while they fit inside 80 chars. No
    gimmick words, no duplicated tokens, full use of the character budget."""
    def present(val: str) -> bool:  # whole-word, accent-insensitive: brand
        # "Pokémon" counts as present when the title already says "Pokemon"
        return re.search(r"\b" + re.escape(_norm(val)) + r"\b", _norm(base)) is not None

    # A title written for eBay wins outright: it was composed against eBay's
    # 80 characters and its keyword ranking, which is a different job from the
    # inventory name.
    written = _clean_title(getattr(item, "title_ebay", "") or "")
    if written:
        return _truncate_title(written)

    base = _clean_title(item.title)
    brand = _clean_title(item.brand)
    if brand and not present(brand):
        base = f"{brand} {base}".strip()
    # append the specifics buyers filter/search by, if absent and there's room.
    # take just the first clean token of a multi-value field ("Turquoise, Blue"
    # -> "Turquoise", "M / UK 12-14" -> "M") so the title stays readable.
    for extra in (item.colour, item.material, item.size):
        val = re.split(r"[,/]", _clean_title(extra))[0].strip()
        if not val or present(val):
            continue
        if len(base) + 1 + len(val) <= EBAY_TITLE_LIMIT:
            base = f"{base} {val}"
    return _truncate_title(base) or (item.title or "")[:EBAY_TITLE_LIMIT]


# Product-identifier aspects. A REQUIRED one with no real value takes eBay's
# accepted "Does Not Apply" sentinel; a merely-recommended one is left blank
# instead (a bogus "Does Not Apply" measurably lowers search visibility).
_IDENTIFIER_ASPECTS = {
    "mpn", "ean", "upc", "gtin", "isbn", "manufacturer part number",
}


def _is_identifier(name: str) -> bool:
    low = name.lower()
    return low in _IDENTIFIER_ASPECTS or "part number" in low


def _derive_aspect(name: str, allowed: list[str], item: Item,
                   department: str | None) -> str | None:
    """Best real value for an item specific, or None if we can't determine one
    confidently. Fills from structured fields first, then by matching an eBay
    allowed value that appears in the item's text, then a garment-type guess.
    Returning None for a merely-recommended aspect leaves it blank rather than
    guessing — wrong specifics hurt Cassini and buyer trust."""
    low = name.lower()
    text = _norm(f"{item.title} {item.description}")
    if low == "brand" or low.endswith(" brand"):
        return item.brand or "Unbranded"
    if ("colour" in low or "color" in low) and item.colour and (
            low in ("colour", "color", "main colour", "main color")):
        return item.colour
    if "department" in low and department:
        return department
    if ("material" in low or "fabric" in low) and item.material and (
            low in ("material", "fabric", "outer material", "outer shell material")):
        return item.material
    if "uk shoe size" in low and item.size:
        return _clean_shoe_size(item.size)
    if low == "size" and item.size:
        return item.size
    if "country" in low and "manufacture" in low:
        return country_of_origin_for(item)
    # Identifiers (MPN/EAN/…) are handled by the caller: "Does Not Apply" is only
    # acceptable for a REQUIRED one — as a recommended value it hurts visibility.
    if _is_identifier(name):
        return None
    # Match an eBay allowed value that appears in the title/description. Skip the
    # item's own colour/material words: they belong only in the Colour/Material
    # aspects (set directly above) and otherwise bleed into every unrelated
    # aspect that happens to list them (e.g. "Silver" -> Diamond Colour Grade).
    bleed = {_norm(w) for w in (item.colour, item.material) if (w or "").strip()}
    if allowed:
        for v in sorted((a for a in allowed if a), key=len, reverse=True):
            vn = _norm(v)
            if vn in bleed:
                continue
            if re.search(r"\b" + re.escape(vn) + r"\b", text):
                return v
    # free-text Type/Style aspect: guess the garment type from the title
    if low in ("type", "style", "sub-type", "garment type", "product type"):
        for kw in _TYPE_KEYWORDS:
            if kw in text:
                return kw.title()
    return None


# Common garment types, longest/most-specific first, for guessing a value for a
# free-text required aspect (e.g. Style/Type) from the item title.
_TYPE_KEYWORDS = [
    "boxer brief", "boxer short", "boxer", "brief", "trunk", "t-shirt", "tee",
    "polo shirt", "polo", "shirt", "hoodie", "sweatshirt", "sweater", "jumper",
    "cardigan", "joggers", "jogger", "leggings", "shorts", "trousers", "jeans",
    "skirt", "dress", "jacket", "coat", "gilet", "vest", "socks", "hat", "cap",
]


def _pick_aspect_value(allowed: list[str], item: Item) -> str | None:
    """Best value for an otherwise-unmapped required aspect: prefer an eBay
    allowed value that appears in the title, then a neutral value (No Stone /
    Not Specified / …) over an arbitrary first option, else the first allowed
    value; for free-text aspects, guess a garment type from the title."""
    title = _norm(item.title)
    if allowed:
        for v in allowed:
            if v and _norm(v) in title:
                return v
        for v in allowed:  # a neutral value beats an arbitrary first option
            if _norm(v) in _NEUTRAL_VALUES:
                return v
        return allowed[0]  # any valid value satisfies eBay's requirement
    for kw in _TYPE_KEYWORDS:
        if kw in title:
            return kw.title()
    return "Other"


def _normalize_aspect_meta(
    spec: "list[str] | dict | None",
) -> dict[str, dict]:
    """Accept any of the shapes callers pass and return a uniform
    {name: {"required": bool, "values": [allowed]}} map:
      - list of names            -> all treated as required, no allowed values
      - {name: [allowed values]} -> required, with allowed values
      - {name: {"required", "values"}} -> passed through
    """
    out: dict[str, dict] = {}
    if isinstance(spec, dict):
        for name, meta in spec.items():
            if isinstance(meta, dict):
                out[name] = {"required": bool(meta.get("required")),
                             "values": list(meta.get("values") or [])}
            else:  # {name: [allowed]}
                out[name] = {"required": True, "values": list(meta or [])}
    else:
        for name in (spec or []):
            out[name] = {"required": True, "values": []}
    return out


def _fit_to_allowed(value: str, allowed: list[str]) -> str | None:
    """Match our value to one the category accepts, or None.

    With no list, anything goes and the value stands. With a list, try it as
    written, then ignoring case and punctuation ("W33" -> "33"), then as a
    contained token — and give up rather than send something that will be
    rejected at publish."""
    text = (value or "").strip()
    if not text:
        return None
    if not allowed:
        return text
    for option in allowed:
        if option.strip().lower() == text.lower():
            return option

    def bare(v: str) -> str:
        return re.sub(r"[^a-z0-9]", "", v.lower())

    target = bare(text)
    if not target:
        return None
    for option in allowed:
        if bare(option) == target:
            return option
    for option in allowed:
        if target and (target in bare(option) or bare(option) in target):
            return option
    return None


def build_item_aspects(
    item: Item, required_aspects: "list[str] | dict | None" = None,
    default_brand: bool = True, fill_required: bool = True,
) -> dict[str, list[str]]:
    """The full eBay item-specifics map for an item: base aspects from its own
    fields, plus every category aspect eBay asks for — REQUIRED ones (a publish
    is rejected without them) and RECOMMENDED ones (Cassini rewards complete
    item specifics with better ranking + search-filter eligibility). Each
    required aspect always gets a value (a mapping, else a best guess); each
    recommended aspect is filled only when we can derive a real value, never
    guessed. Shared by publish (new listing) and re-optimise (live listing).

    default_brand=False omits Brand entirely when the item has none, instead of
    stamping 'Unbranded' — used when re-optimising a live listing, so we never
    overwrite a real (e.g. Pokémon) listing with a wrong Unbranded value.

    fill_required=False skips the guessed fallback for a required aspect we can't
    derive (no allowed[0], no "Does Not Apply") — used on re-optimise, where the
    listing is already live and a fabricated value (Main Stone=Agate, Metal
    Purity=9ct) is worse than leaving the aspect unset."""
    department = department_for(item)
    meta = _normalize_aspect_meta(required_aspects)

    def allowed_for(name: str) -> list[str]:
        return (meta.get(name) or {}).get("values") or []

    def fitted(name: str, value: str) -> str | None:
        """Our value, said the way this category insists on saying it.

        Some categories publish a closed list and reject anything else ("no
        longer support custom values for Size"). Where a list exists we must
        land on it or leave the aspect off; a near miss is a failed publish."""
        return _fit_to_allowed(value, allowed_for(name))

    aspects: dict[str, list[str]] = {}
    if item.brand:
        brand = fitted("Brand", item.brand)
        aspects["Brand"] = [brand or item.brand]
    elif default_brand:
        aspects["Brand"] = ["Unbranded"]
    for name, raw in (("Size", item.size), ("Colour", item.colour),
                      ("Material", item.material)):
        if not raw:
            continue
        value = fitted(name, raw)
        if value:
            aspects[name] = [value]
    if department:
        aspects["Department"] = [department]
    aspects["Country/Region of Manufacture"] = [country_of_origin_for(item)]

    for name, meta in meta.items():
        if name in aspects:
            continue
        val = _derive_aspect(name, meta["values"], item, department)
        if val is not None:
            # the derived value must land on the category's list too, or the
            # publish is rejected exactly as a custom one would be
            val = _fit_to_allowed(val, meta["values"])
        if val is None and meta["required"] and fill_required:
            # publish: a required aspect must have *something* or it's rejected
            val = "Does Not Apply" if _is_identifier(name) else _pick_aspect_value(
                meta["values"], item)
        if val:
            aspects[name] = [val]
    return aspects


def build_inventory_item_payload(
    item: Item, image_urls: list[str],
    required_aspects: "list[str] | dict | None" = None,
    condition: str | None = None,
    condition_descriptors: "list[dict] | None" = None,
) -> dict:
    aspects = build_item_aspects(item, required_aspects)
    product = {
        "title": seo_title(item),
        "description": to_ebay_html(item.description or item.title),
        "imageUrls": image_urls,
    }
    if aspects:
        product["aspects"] = aspects

    payload_condition = condition or CONDITION_MAP[item.condition]
    extra = {}
    if condition_descriptors:
        # e.g. [{"name": "40001", "values": ["400010"]}] — Card Condition
        # "Near mint or better". Required by the card categories.
        extra["conditionDescriptors"] = condition_descriptors
    return {
        "product": product,
        "condition": payload_condition,
        **extra,
        "availability": {"shipToLocationAvailability": {"quantity": max(1, item.remaining)}},
        # Some categories (trainers, for one) refuse to publish without a
        # package size (error 25002 "Select the package size that best fits
        # your item"). PACKAGE_THICK_ENVELOPE is eBay UK's "parcel" — the
        # US-style PARCEL_OR_PADDED_ENVELOPE is rejected on EBAY_GB (25101).
        "packageWeightAndSize": {
            "packageType": "PACKAGE_THICK_ENVELOPE",
            "weight": {"value": 1.0, "unit": "KILOGRAM"},
        },
    }


def build_offer_payload(
    item: Item,
    category_id: str,
    settings: EbaySettings,
    policies: dict[str, str],
) -> dict:
    return {
        "sku": item.sku,
        "marketplaceId": settings.marketplace_id,
        "format": "FIXED_PRICE",
        "availableQuantity": max(1, item.remaining),
        "categoryId": str(category_id),
        "listingDescription": to_ebay_html(item.description or item.title),
        "pricingSummary": {
            "price": {
                "value": f"{item.effective_price(Platform.EBAY):.2f}",
                "currency": "GBP",
            }
        },
        "listingPolicies": {
            "fulfillmentPolicyId": policies["fulfillment"],
            "paymentPolicyId": policies["payment"],
            "returnPolicyId": policies["return"],
            "bestOfferTerms": {"bestOfferEnabled": settings.best_offer},
        },
        "merchantLocationKey": settings.merchant_location_key,
    }


class EbayAdapter(PlatformAdapter):
    platform = Platform.EBAY

    def __init__(
        self,
        auth: EbayAuth,
        settings: EbaySettings,
        transport: httpx.BaseTransport | None = None,
    ):
        self.auth = auth
        self.settings = settings
        self.api_base = auth.urls["api_base"]
        self._client = httpx.Client(transport=transport, timeout=60)
        self._policies: dict[str, str] | None = None

    # ---------- low-level ----------

    def _request(self, method: str, path: str, *, json_body: dict | None = None) -> httpx.Response:
        resp = self._client.request(
            method,
            f"{self.api_base}{path}",
            json=json_body,
            headers={
                "Authorization": f"Bearer {self.auth.access_token()}",
                "Content-Type": "application/json",
                "Content-Language": "en-GB",
                "Accept-Language": "en-GB",
            },
        )
        if resp.status_code >= 400:
            blocked = listing_block_message(resp.text)
            if blocked:
                # account-level, not item-level: retrying the next item just
                # throws another rejected listing attempt at a flagged account
                raise EbayListingBlocked(blocked)
            raise EbayError(f"{method} {path} -> {resp.status_code}: {resp.text[:800]}")
        return resp

    # ---------- policies & location (one-time account prerequisites) ----------

    def get_policies(self) -> dict[str, str]:
        """Business policy IDs for offers. Uses config values if set, otherwise
        picks the first policy of each type on the account and caches it."""
        if self._policies:
            return self._policies
        s = self.settings
        if s.fulfillment_policy_id and s.payment_policy_id and s.return_policy_id:
            self._policies = {
                "fulfillment": s.fulfillment_policy_id,
                "payment": s.payment_policy_id,
                "return": s.return_policy_id,
            }
            return self._policies

        # One cache file per account. A single shared file handed one account's
        # policy IDs to another, and eBay rejected the publish with "invalid
        # data in the associated Fulfillment policy" — which reads like a
        # broken policy rather than the wrong account's.
        account = re.sub(r"[^A-Za-z0-9_-]", "", getattr(self.auth, "account", "") or "")
        cache = paths.data_dir() / (f"ebay_policies_{account}.json" if account
                                    else "ebay_policies.json")
        if cache.exists():
            self._policies = json.loads(cache.read_text(encoding="utf-8"))
            return self._policies

        found = {}
        for kind, endpoint, list_key, id_key in [
            ("fulfillment", "fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId"),
            ("payment", "payment_policy", "paymentPolicies", "paymentPolicyId"),
            ("return", "return_policy", "returnPolicies", "returnPolicyId"),
        ]:
            try:
                resp = self._request(
                    "GET",
                    f"/sell/account/v1/{endpoint}?marketplace_id={self.settings.marketplace_id}",
                )
            except EbayError as exc:
                if "20403" in str(exc):
                    raise EbayError(
                        f"eBay account {account or 'default'} is not opted in to "
                        f"Business Policies, so the Inventory API can't publish "
                        f"there. Turn them on in eBay (Account > Business "
                        f"policies), or list this item on the other account."
                    ) from exc
                raise
            policies = resp.json().get(list_key, [])
            if not policies:
                raise EbayError(
                    f"No {kind} policy found on eBay account "
                    f"{account or 'default'}. Create business policies in eBay "
                    f"(or set the IDs in config.yaml) first."
                )
            found[kind] = policies[0][id_key]

        paths.data_dir().mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(found, indent=2), encoding="utf-8")
        self._policies = found
        return found

    def ensure_location(self) -> None:
        key = self.settings.merchant_location_key
        resp = self._client.get(
            f"{self.api_base}/sell/inventory/v1/location/{key}",
            headers={"Authorization": f"Bearer {self.auth.access_token()}"},
        )
        if resp.status_code == 200:
            return
        if not self.settings.location_postcode:
            raise EbayError(
                "No inventory location on the account and no postcode in config.yaml "
                "(ebay.location.postcode). Set it, then retry."
            )
        self._request(
            "POST",
            f"/sell/inventory/v1/location/{key}",
            json_body={
                "location": {
                    "address": {
                        "postalCode": self.settings.location_postcode,
                        "country": self.settings.location_country,
                    }
                },
                "locationTypes": ["WAREHOUSE"],
                "name": "Home",
            },
        )

    # ---------- photos (Trading API -> eBay Picture Services URLs) ----------

    def upload_photo(self, image_bytes: bytes) -> str:
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<UploadSiteHostedPicturesRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<PictureName>crosslister</PictureName>"
            "</UploadSiteHostedPicturesRequest>"
        )
        resp = self._client.post(
            f"{self.api_base}/ws/api.dll",
            headers={
                "X-EBAY-API-CALL-NAME": "UploadSiteHostedPictures",
                "X-EBAY-API-SITEID": SITE_ID_UK,
                "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
                "X-EBAY-API-IAF-TOKEN": self.auth.access_token(),
            },
            files={
                "XML Payload": (None, xml, "text/xml"),
                "image": ("image.jpg", image_bytes, "image/jpeg"),
            },
        )
        if resp.status_code != 200:
            raise EbayError(f"Photo upload failed ({resp.status_code}): {resp.text[:500]}")
        if "<ErrorCode>518</ErrorCode>" in resp.text or "usage limit" in resp.text.lower():
            raise EbayQuotaError(
                "eBay daily photo-upload limit reached — resume crosslisting "
                "after it resets (~midnight US Pacific).")
        match = re.search(r"<FullURL>(.*?)</FullURL>", resp.text)
        if not match:
            raise EbayError(f"Photo upload: no FullURL in response: {resp.text[:500]}")
        return match.group(1).replace("&amp;", "&")

    def upload_item_photos(self, item: Item) -> list[str]:
        """Upload each photo to eBay Picture Services, reusing a cached EPS URL
        when we already hosted that exact file — so retries and re-lists don't
        re-spend the daily upload quota. The cache is written on the photo ORM
        rows, persisted by the caller's session."""
        urls = []
        for photo in item.photos:
            cached = getattr(photo, "ebay_url", "") or ""
            if cached:
                urls.append(cached)
                continue
            file_path = paths.photos_dir() / item.sku / photo.filename
            url = self.upload_photo(file_path.read_bytes())
            try:
                photo.ebay_url = url
            except Exception:
                pass  # detached/plain object — caching is best-effort
            urls.append(url)
        return urls

    def update_quantity(self, sku: str, quantity: int, offer_id: str = "",
                        listing_id: str = "") -> None:
        """Push a new available quantity to a live eBay listing. Two paths:
          - ours (offer_id set): the fast Inventory-API price/quantity endpoint,
            keyed by SKU.
          - imported (no offer_id): Trading ReviseInventoryStatus, keyed by
            ItemID. The Inventory API doesn't know an imported listing's SKU, so
            calling it there fails with 25002/25604 'SKU not found' — this is the
            path that error came from.
        `quantity` is the desired AVAILABLE count (item.remaining)."""
        want = max(0, quantity)
        if offer_id:
            req: dict = {"sku": sku,
                         "shipToLocationAvailability": {"quantity": want},
                         "offers": [{"offerId": offer_id, "availableQuantity": want}]}
            self._request("POST", "/sell/inventory/v1/bulk_update_price_quantity",
                          json_body={"requests": [req]})
            return
        if listing_id:
            # eBay's Quantity is the TOTAL (sold + available), so set it to
            # sold + want, leaving `want` units available for sale.
            sold = self._trading_quantity_sold(listing_id)
            self._trading_set_quantity(listing_id, sold + want)
            return
        raise EbayError(f"No eBay offer or listing id to sync quantity for {sku}")

    def _trading_quantity_sold(self, listing_id: str) -> int:
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<ItemID>{listing_id}</ItemID>'
               '<DetailLevel>ReturnSummary</DetailLevel></GetItemRequest>')
        resp = self._trading_call("GetItem", xml)
        return int(_first(r"<QuantitySold>(\d+)</QuantitySold>", resp.text) or 0)

    def _trading_set_quantity(self, listing_id: str, total_quantity: int) -> None:
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<ReviseInventoryStatusRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<InventoryStatus><ItemID>{listing_id}</ItemID>'
               f'<Quantity>{max(0, int(total_quantity))}</Quantity></InventoryStatus>'
               '</ReviseInventoryStatusRequest>')
        resp = self._trading_call("ReviseInventoryStatus", xml)
        text = resp.text
        if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
            raise EbayQuotaError("eBay daily call limit reached — quantity sync deferred.")
        if _first(r"<Ack>(\w+)</Ack>", text) == "Failure":
            raise EbayError(f"ReviseInventoryStatus {listing_id} failed: "
                            f"{_first(r'<LongMessage>(.*?)</LongMessage>', text) or text[:200]}")

    def connected_user_id(self) -> str:
        """The eBay UserID this app is authenticated as ("" if it can't tell).
        Cached for the process — it never changes without a reconnect."""
        if getattr(self, "_user_id", None) is None:
            try:
                resp = self._trading_call(
                    "GetUser",
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<GetUserRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
                    '</GetUserRequest>')
                self._user_id = _first(r"<UserID>(.*?)</UserID>", resp.text) or ""
            except Exception:
                self._user_id = ""
        return self._user_id

    def listing_owner(self, listing_id: str) -> dict:
        """{"seller": UserID, "status": ListingStatus, "title": ...} for ANY eBay
        listing — GetItem works across sellers, which is how a listing made on
        another account can be recognised as such instead of being mistaken for
        one of ours that vanished."""
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<ItemID>{listing_id}</ItemID></GetItemRequest>')
        resp = self._trading_call("GetItem", xml)
        text = resp.text
        if _first(r"<Ack>(\w+)</Ack>", text) not in ("Success", "Warning"):
            raise EbayError(_first(r"<LongMessage>(.*?)</LongMessage>", text)
                            or "eBay didn't recognise that item number")
        seller = re.search(r"<Seller>.*?<UserID>(.*?)</UserID>", text, re.S)
        return {
            "seller": seller.group(1) if seller else "",
            "status": _first(r"<ListingStatus>(\w+)</ListingStatus>", text) or "",
            "title": _first(r"<Title>(.*?)</Title>", text) or "",
        }

    def active_listing_ids(self) -> set[str]:
        """Every currently-ACTIVE eBay listing ID, from one paginated
        GetMyeBaySelling sweep (200/page → typically a single Trading call).
        Diffing against this is ~90x cheaper than a GetItem per listing, which
        used to drain the shared 5,000/day Trading pool. Raises on a hard failure
        so callers never mistake a broken fetch for 'everything ended'."""
        ids: set[str] = set()
        page = 1
        while page <= 60:
            xml = ('<?xml version="1.0" encoding="utf-8"?>'
                   '<GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
                   '<ActiveList><Include>true</Include>'
                   '<Pagination><EntriesPerPage>200</EntriesPerPage>'
                   f'<PageNumber>{page}</PageNumber></Pagination>'
                   '</ActiveList></GetMyeBaySellingRequest>')
            resp = self._trading_call("GetMyeBaySelling", xml)
            text = resp.text
            if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
                raise EbayQuotaError("eBay daily call limit reached — listing reconcile deferred.")
            if _first(r"<Ack>(\w+)</Ack>", text) not in ("Success", "Warning"):
                raise EbayError("GetMyeBaySelling failed: "
                                f"{_first(r'<LongMessage>(.*?)</LongMessage>', text) or text[:200]}")
            block = _first(r"<ActiveList>(.*?)</ActiveList>", text)
            ids.update(re.findall(r"<ItemID>(\d+)</ItemID>", block))
            total = _first(r"<TotalNumberOfPages>(\d+)</TotalNumberOfPages>", text)
            if not total or page >= int(total):
                break
            page += 1
        return ids

    # ---------- PlatformAdapter interface ----------

    def publish(self, item: Item, category_id: str | None = None,
                condition: str | None = None,
                condition_descriptors: "list[dict] | None" = None) -> ListingRef:
        if not item.photos:
            raise EbayError("Item has no photos — eBay requires at least one")
        if item.effective_price(Platform.EBAY) <= 0:
            raise EbayError("Item price must be greater than zero")
        if not category_id:
            raise EbayError("No eBay category ID — set one in mappings/categories.json "
                            "or pick a suggestion")

        self.ensure_location()
        policies = self.get_policies()
        image_urls = self.upload_item_photos(item)
        category_aspects = self._category_aspects(category_id)

        # a category with its own condition vocabulary overrides the default
        condition = condition or CATEGORY_CONDITIONS.get(str(category_id or ""))
        inv_body = build_inventory_item_payload(
            item, image_urls, category_aspects, condition=condition,
            condition_descriptors=condition_descriptors)
        self._request("PUT", f"/sell/inventory/v1/inventory_item/{item.sku}", json_body=inv_body)
        offer_body = build_offer_payload(item, category_id, self.settings, policies)
        offer_id = self._create_or_update_offer(item.sku, offer_body)

        # eBay is eventually-consistent: a freshly PUT inventory item can 400 with
        # 25604 "Availability not found" on publish. Retry with a short backoff,
        # re-PUTting the inventory item to refresh availability.
        import time as _time
        listing_id = None
        last_exc = None
        for attempt in range(4):
            try:
                publish_resp = self._request(
                    "POST", f"/sell/inventory/v1/offer/{offer_id}/publish", json_body={})
                listing_id = publish_resp.json()["listingId"]
                break
            except EbayError as exc:
                if "25604" not in str(exc) and "Availability not found" not in str(exc):
                    raise
                last_exc = exc
                _time.sleep(2 + attempt * 2)  # 2s, 4s, 6s
                self._request("PUT", f"/sell/inventory/v1/inventory_item/{item.sku}",
                              json_body=inv_body)
        if listing_id is None:
            raise last_exc or EbayError("Publish failed: availability not found")

        if self.settings.promote:
            # Promotion failure must never fail the publish — the listing is live.
            # But LOG it (it used to be swallowed silently, which is how ~dozens of
            # listings ended up unpromoted with no trace).
            try:
                self.promote(item.sku, self.settings.promote_ad_rate,
                             listing_id=str(listing_id))
            except EbayError as exc:
                logger.warning("Promoted Listings failed for %s: %s", item.sku, exc)

        domain = "sandbox.ebay.co.uk" if self.settings.environment == "sandbox" else "ebay.co.uk"
        return ListingRef(
            platform=Platform.EBAY,
            listing_id=str(listing_id),
            offer_id=str(offer_id),
            url=f"https://www.{domain}/itm/{listing_id}",
        )

    # ---------- re-optimise a LIVE listing (SEO title + item specifics) ----------

    def reoptimise_listing(self, item: Item, listing_id: str, offer_id: str = "",
                           dry_run: bool = False) -> dict:
        """Re-apply the Cassini-optimised title + full item specifics to a listing
        that is ALREADY live. Two paths, chosen by how it was created:
          - ours (offer_id set): replace the Inventory-API inventory item, which
            propagates to the live listing — no photo re-upload, reuses hosted images.
          - imported (no offer_id): ReviseFixedPriceItem over the Trading API,
            changing only Title + ItemSpecifics.
        Returns {path, old_title, new_title, old_specifics, new_specifics, applied}."""
        new_title = seo_title(item)
        if offer_id:
            return self._reoptimise_inventory(item, offer_id, new_title, dry_run)
        return self._reoptimise_trading(item, listing_id, new_title, dry_run)

    def _reoptimise_inventory(self, item: Item, offer_id: str, new_title: str,
                              dry_run: bool) -> dict:
        offer = self._request("GET", f"/sell/inventory/v1/offer/{offer_id}").json()
        category_id = str(offer.get("categoryId") or "")
        meta = self._category_aspects(category_id) if category_id else {}
        # required aspects must be present or eBay rejects the revise; fill
        # them with a sensible/neutral fallback (never a colour-bleed), and never
        # stamp Unbranded onto a live listing that has no brand.
        new_aspects = build_item_aspects(item, meta, default_brand=False,
                                         fill_required=True)
        inv = self._request(
            "GET", f"/sell/inventory/v1/inventory_item/{item.sku}").json()
        product = inv.get("product") or {}
        old_title = product.get("title", "")
        old_aspects = product.get("aspects") or {}
        result = {"path": "inventory", "old_title": old_title, "new_title": new_title,
                  "old_specifics": len(old_aspects),
                  "new_specifics": len(new_aspects), "applied": False}
        if dry_run:
            return result
        product["title"] = new_title
        # replace, don't merge: our derived set is authoritative, so no stale or
        # previously-mis-derived aspect can linger on the listing.
        product["aspects"] = new_aspects
        inv["product"] = product
        self._request("PUT", f"/sell/inventory/v1/inventory_item/{item.sku}",
                      json_body=inv)
        result["applied"] = True
        return result

    def _reoptimise_trading(self, item: Item, listing_id: str, new_title: str,
                            dry_run: bool) -> dict:
        info = self._trading_get_item(listing_id)
        old_title = info.get("title", "")
        meta = self._category_aspects(info["category_id"]) if info.get("category_id") else {}
        # required aspects must be present or eBay rejects the revise; fill with a
        # sensible/neutral fallback, never Unbranded on a live listing.
        new_aspects = build_item_aspects(item, meta, default_brand=False,
                                         fill_required=True)
        # replace, don't merge: ReviseFixedPriceItem swaps the whole ItemSpecifics
        # set, so sending only our derived values also clears any earlier bad ones.
        specifics = {k: v[0] for k, v in new_aspects.items() if v}
        result = {"path": "trading", "old_title": old_title, "new_title": new_title,
                  "old_specifics": len(info.get("specifics") or {}),
                  "new_specifics": len(specifics), "applied": False}
        if info.get("has_variations"):
            # variation listings hold specifics per-variation; only the title is
            # safe to revise at item level.
            specifics = None
        if dry_run:
            return result
        self._trading_revise(listing_id, new_title, specifics)
        result["applied"] = True
        return result

    def _trading_get_item(self, listing_id: str) -> dict:
        """GetItem (Trading) → {title, category_id, specifics{name:value}, has_variations}."""
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<ItemID>{listing_id}</ItemID>'
               '<IncludeItemSpecifics>true</IncludeItemSpecifics>'
               '<DetailLevel>ReturnAll</DetailLevel></GetItemRequest>')
        resp = self._trading_call("GetItem", xml)
        text = resp.text
        title = _first(r"<Title>(.*?)</Title>", text)
        category_id = _first(r"<PrimaryCategory>.*?<CategoryID>(\d+)</CategoryID>", text)
        specifics: dict[str, str] = {}
        for m in re.finditer(
            r"<NameValueList>\s*<Name>(.*?)</Name>\s*<Value>(.*?)</Value>", text, re.S):
            name = _html.unescape(m.group(1)).strip()
            value = _html.unescape(m.group(2)).strip()
            if name and value and name not in specifics:
                specifics[name] = value
        return {"title": _html.unescape(title).strip(), "category_id": category_id,
                "specifics": specifics, "has_variations": "<Variations>" in text}

    def revise_text(self, listing_id: str, title: str = "",
                    description: str = "") -> None:
        """Put a new title and/or description on a live listing.

        Separate from reoptimise_listing, which also rewrites specifics: this
        is for catching a listing up with text that changed in inventory,
        leaving everything else on the listing alone."""
        blocks = [f"<ItemID>{listing_id}</ItemID>"]
        if title:
            blocks.append(
                f"<Title>{_html.escape(_truncate_title(title), quote=True)}</Title>")
        if description:
            blocks.append("<Description><![CDATA["
                          + to_ebay_html(description) + "]]></Description>")
        if len(blocks) == 1:
            return

        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<Item>{"".join(blocks)}</Item></ReviseFixedPriceItemRequest>')
        text = self._trading_call("ReviseFixedPriceItem", xml).text
        if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
            raise EbayQuotaError("eBay daily call limit reached — resume later.")
        if _first(r"<Ack>(\w+)</Ack>", text) == "Failure":
            message = _first(r"<LongMessage>(.*?)</LongMessage>", text) or text[:300]
            raise EbayError(f"Revise {listing_id} failed: {message}")

    def replace_photos(self, listing_id: str, item: Item) -> int:
        """Put the item's current photos on a live listing, in their order.

        eBay replaces the whole picture set rather than merging, so every photo
        is sent each time — uploads are cached on the photo rows, so a re-run
        costs no extra quota. Returns how many pictures the listing now has."""
        urls = self.upload_item_photos(item)
        if not urls:
            raise EbayError(f"{item.sku} has no photos to send")

        pictures = "".join(f"<PictureURL>{_html.escape(u, quote=True)}</PictureURL>"
                           for u in urls[:24])       # eBay's cap is 24
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<Item><ItemID>{listing_id}</ItemID>'
               f'<PictureDetails>{pictures}</PictureDetails>'
               '</Item></ReviseFixedPriceItemRequest>')
        resp = self._trading_call("ReviseFixedPriceItem", xml)
        text = resp.text
        if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
            raise EbayQuotaError("eBay daily call limit reached — try the photo "
                                 "swap again after it resets.")
        if _first(r"<Ack>(\w+)</Ack>", text) == "Failure":
            message = _first(r"<LongMessage>(.*?)</LongMessage>", text) or text[:300]
            raise EbayError(f"Photo swap on {listing_id} failed: {message}")
        return len(urls[:24])

    def _trading_revise(self, listing_id: str, title: str,
                        specifics: "dict[str, str] | None") -> None:
        blocks = [f"<ItemID>{listing_id}</ItemID>",
                  f"<Title>{_html.escape(title, quote=True)}</Title>"]
        if specifics:
            nvl = "".join(
                f"<NameValueList><Name>{_html.escape(n, quote=True)}</Name>"
                f"<Value>{_html.escape(str(v), quote=True)}</Value></NameValueList>"
                for n, v in specifics.items() if v)
            if nvl:
                blocks.append(f"<ItemSpecifics>{nvl}</ItemSpecifics>")
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<Item>{"".join(blocks)}</Item></ReviseFixedPriceItemRequest>')
        resp = self._trading_call("ReviseFixedPriceItem", xml)
        text = resp.text
        if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
            raise EbayQuotaError(
                "eBay daily call limit reached — resume the re-optimise later.")
        if _first(r"<Ack>(\w+)</Ack>", text) in ("Failure",):
            msg = _first(r"<LongMessage>(.*?)</LongMessage>", text) or text[:300]
            raise EbayError(f"ReviseFixedPriceItem {listing_id} failed: {msg}")

    def _trading_call(self, call_name: str, xml: str) -> httpx.Response:
        return self._client.post(
            f"{self.api_base}/ws/api.dll",
            headers={
                "X-EBAY-API-CALL-NAME": call_name,
                "X-EBAY-API-SITEID": SITE_ID_UK,
                "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
                "X-EBAY-API-IAF-TOKEN": self.auth.access_token(),
            },
            content=xml,
        )

    def relist(self, listing_id: str, dispatch_days: int | None = None,
               price: "Decimal | None" = None) -> str:
        """Put an ended listing back up, and return the NEW listing id.

        The listing rebuilds itself from the ended one, so everything it
        already had is kept. `dispatch_days` sets DispatchTimeMax (eBay's
        handling time) — the reason this exists: a pre-sale needs weeks, not
        the one day a normal policy promises.

        Works on accounts with no Business Policies, which the Inventory API
        cannot list to at all."""
        fields = [f"<ItemID>{listing_id}</ItemID>"]
        if dispatch_days is not None:
            fields.append(f"<DispatchTimeMax>{int(dispatch_days)}</DispatchTimeMax>")
        if price is not None:
            fields.append(f"<StartPrice>{price:.2f}</StartPrice>")
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<RelistFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f'<Item>{"".join(fields)}</Item>'
            '</RelistFixedPriceItemRequest>'
        )
        response = self._trading_call("RelistFixedPriceItem", xml)
        text = response.text
        if response.status_code != 200:
            raise EbayError(f"RelistFixedPriceItem -> {response.status_code}: "
                            f"{text[:400]}")
        new_id = re.search(r"<ItemID>(\d+)</ItemID>", text)
        if not new_id:
            errors = re.findall(r"<LongMessage>(.*?)</LongMessage>", text, re.S)
            raise EbayError("Relist failed: "
                            + ("; ".join(errors)[:400] if errors else text[:400]))
        return new_id.group(1)

    # ---------- Promoted Listings (Marketing API) ----------

    def _ensure_campaign(self) -> str:
        """One COST_PER_SALE 'general' campaign that all ads attach to. The id is
        cached on disk; created on first use. Needs the sell.marketing scope.

        One cache file PER ACCOUNT. A campaign belongs to the seller who made
        it, so a shared file handed one account's campaign id to the other and
        every ad created under it failed — the listing published unpromoted,
        which is invisible until you notice nothing is being promoted. Same
        mistake the business-policy cache made, same fix."""
        account = re.sub(r"[^A-Za-z0-9_-]", "",
                         getattr(self.auth, "account", "") or "")
        cache = paths.data_dir() / (f"ebay_campaign_{account}.json" if account
                                    else "ebay_campaign.json")
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))["campaign_id"]

        mkt = self.settings.marketplace_id
        # reuse an existing CrossLister campaign if present
        resp = self._request("GET", f"/sell/marketing/v1/ad_campaign?marketplace_id={mkt}")
        for c in resp.json().get("campaigns", []):
            if c.get("campaignName", "").startswith("CrossLister"):
                campaign_id = str(c["campaignId"])
                break
        else:
            body = {
                "campaignName": "CrossLister Promoted",
                "marketplaceId": mkt,
                "fundingStrategy": {"fundingModel": "COST_PER_SALE"},
                "startDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }
            create = self._request("POST", "/sell/marketing/v1/ad_campaign", json_body=body)
            location = create.headers.get("location", "")
            campaign_id = location.rstrip("/").split("/")[-1]

        paths.data_dir().mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"campaign_id": campaign_id}, indent=2), encoding="utf-8")
        return campaign_id

    def promote(self, sku: str, ad_rate_percent: float, listing_id: str = "") -> None:
        """Add the item to the Promoted Listings campaign. Idempotent: an existing
        ad is left as-is / updated, not duplicated.

        Two ad-creation paths, because a listing can only be referenced the way it
        was created: Inventory-API listings by inventory reference (SKU), and
        Trading-API listings (no offer) by their eBay listing id. Both endpoints
        return HTTP 200/207 with per-item errors in the BODY, not the status — so
        we parse the body; otherwise a failed promotion looks like success.

        On a DYNAMIC-rate campaign eBay sets the ad rate itself (capped in Seller
        Hub), and sending a bidPercentage is rejected (error 35010) — so we omit it
        and only send our rate on FIXED-rate campaigns."""
        campaign_id = self._ensure_campaign()
        dynamic = self._campaign_is_dynamic(campaign_id)
        body = {"inventoryReferenceId": sku, "inventoryReferenceType": "INVENTORY_ITEM"}
        if not dynamic:
            body["bidPercentage"] = f"{ad_rate_percent:.1f}"
        err = self._promote_call(
            f"/sell/marketing/v1/ad_campaign/{campaign_id}/create_ads_by_inventory_reference",
            body)
        if err is None:
            return
        errid, msg = err
        low = (msg or "").lower()
        if errid == 35036 or "already" in low:  # ad exists
            if dynamic:
                return  # eBay controls the rate — nothing to update
            self._request(
                "POST",
                f"/sell/marketing/v1/ad_campaign/{campaign_id}"
                f"/update_ads_bid_by_inventory_reference",
                json_body=body,
            )
            return
        if listing_id:
            # Anything else, with a listing id in hand: try the Trading-API
            # path before giving up. A listing made by hand on eBay has no
            # inventory item, and eBay words that as "No promotable listings
            # found for inventory reference Id X" — which matched neither the
            # 35049 nor the "not found" this used to test for, so 29 of 75
            # listings failed to promote with the fallback sitting right there.
            # Matching on the error text is what broke; the fallback is cheap
            # and safe (an existing ad counts as success), so it is worth
            # trying for any failure that isn't "already promoted".
            self._promote_by_listing(campaign_id, str(listing_id), ad_rate_percent, dynamic)
            return
        raise EbayError(f"Promote failed for {sku}: [{errid}] {msg}")

    def _promote_by_listing(self, campaign_id: str, listing_id: str,
                            ad_rate_percent: float, dynamic: bool) -> None:
        """Promote a Trading-API listing by its eBay listing id. An existing ad
        counts as success (the listing is promoted either way)."""
        item = {"listingId": listing_id}
        if not dynamic:
            item["bidPercentage"] = f"{ad_rate_percent:.1f}"
        err = self._promote_call(
            f"/sell/marketing/v1/ad_campaign/{campaign_id}/bulk_create_ads_by_listing_id",
            {"requests": [item]})
        if err is None or err[0] == 35036 or "already" in (err[1] or "").lower():
            return
        raise EbayError(f"Promote-by-listing failed for {listing_id}: {err[1]}")

    def _campaign_is_dynamic(self, campaign_id: str) -> bool:
        """True if the campaign uses eBay's DYNAMIC ad-rate strategy (eBay picks
        the rate, capped in Seller Hub). Such campaigns reject a bidPercentage.
        Read fresh once per adapter instance so a Seller-Hub change is picked up."""
        if not hasattr(self, "_camp_dynamic"):
            try:
                data = self._request(
                    "GET", f"/sell/marketing/v1/ad_campaign/{campaign_id}").json()
                strat = (data.get("fundingStrategy") or {}).get("adRateStrategy", "")
                self._camp_dynamic = str(strat).upper() == "DYNAMIC"
            except Exception:
                self._camp_dynamic = False
        return self._camp_dynamic

    def _promote_call(self, path: str, body: dict) -> tuple[int | None, str] | None:
        """POST a create/promote request and return (errorId, message) for the
        first real error — whether eBay reports it as HTTP >=400 (raised) or in a
        200/207 body — or None on success. The create endpoints do both."""
        try:
            resp = self._request("POST", path, json_body=body)
        except EbayError as exc:
            m = re.search(r'"errorId"\s*:\s*(\d+)', str(exc))
            return (int(m.group(1)) if m else None, str(exc))
        try:
            data = resp.json()
        except ValueError:
            return None
        for e in (data.get("errors") or []):            # single-reference shape
            return (e.get("errorId"), e.get("message", ""))
        for r in (data.get("responses") or []):          # bulk (per-listing) shape
            if int(r.get("statusCode", 200)) >= 300:
                errs = r.get("errors") or []
                e = errs[0] if errs else {}
                return (e.get("errorId"), e.get("message", ""))
        return None

    def _category_aspects(self, category_id: str) -> dict[str, dict]:
        """All the item specifics eBay wants for a category, REQUIRED and
        RECOMMENDED, as {name: {"required": bool, "values": [allowed]}} (cached).
        Filling recommended specifics — not just required — is a real Cassini
        ranking + search-filter lever, so we pull both. Purely-optional aspects
        are skipped to avoid noise. Allowed values let unmapped required aspects
        be filled with a valid choice so the publish isn't rejected."""
        if not hasattr(self, "_aspect_cache"):
            self._aspect_cache: dict[str, dict[str, dict]] = {}
        if category_id in self._aspect_cache:
            return self._aspect_cache[category_id]
        wanted: dict[str, dict] = {}
        try:
            from app.platforms.ebay.categories import CategoryService

            tree = CategoryService(self.auth).default_tree_id()
            resp = self._client.get(
                f"{self.api_base}/commerce/taxonomy/v1/category_tree/{tree}"
                f"/get_item_aspects_for_category?category_id={category_id}",
                headers={"Authorization": f"Bearer {self.auth.app_token()}"},
            )
            if resp.status_code == 200:
                for a in resp.json().get("aspects", []):
                    con = a.get("aspectConstraint", {})
                    required = bool(con.get("aspectRequired"))
                    recommended = (con.get("aspectUsage", "") == "RECOMMENDED")
                    if not (required or recommended):
                        continue  # skip purely-optional aspects
                    name = a.get("localizedAspectName")
                    vals = [v.get("localizedValue") for v in a.get("aspectValues", [])
                            if v.get("localizedValue")]
                    if name:
                        wanted[name] = {"required": required, "values": vals}
        except Exception:
            pass  # best-effort — publish still sends the base aspects
        self._aspect_cache[category_id] = wanted
        return wanted

    def published_listing_id(self, offer_id: str) -> str:
        """If a (draft) offer has since been published on eBay, return its live
        listing id; else "". Used to detect drafts the seller published in
        Seller Hub."""
        if not offer_id:
            return ""
        try:
            offer = self._request("GET", f"/sell/inventory/v1/offer/{offer_id}").json()
        except Exception:
            return ""
        if str(offer.get("status", "")).upper() == "PUBLISHED":
            return str(offer.get("listing", {}).get("listingId", "")) or "published"
        return ""

    def offer_stock(self, offer_id: str) -> dict:
        """eBay's authoritative unit counts for an offer: how many have sold and
        how many are still available. Lets us track a multi-quantity listing
        unit-by-unit instead of treating one sale as the whole listing selling
        out. Returns {} on error."""
        if not offer_id:
            return {}
        try:
            o = self._request("GET", f"/sell/inventory/v1/offer/{offer_id}").json()
        except Exception:
            return {}
        listing = o.get("listing") or {}
        return {
            "available": int(o.get("availableQuantity") or 0),
            "sold": int(listing.get("soldQuantity") or 0),
            "status": str(listing.get("listingStatus") or o.get("status") or "").upper(),
        }

    def _find_offer_id(self, sku: str) -> str | None:
        resp = self._request("GET", f"/sell/inventory/v1/offer?sku={sku}")
        offers = resp.json().get("offers", [])
        return str(offers[0]["offerId"]) if offers else None

    def _create_or_update_offer(self, sku: str, offer_body: dict) -> str:
        """Idempotent: create the offer, or if one already exists for this SKU
        (a prior publish that failed after offer creation), reuse and update it.
        Retrying a publish must never dead-end on 'Offer entity already exists'."""
        try:
            resp = self._request("POST", "/sell/inventory/v1/offer", json_body=offer_body)
            return str(resp.json()["offerId"])
        except EbayError as exc:
            if "already exists" not in str(exc):
                raise
            offer_id = self._find_offer_id(sku)
            if not offer_id:
                raise
            self._request(
                "PUT", f"/sell/inventory/v1/offer/{offer_id}", json_body=offer_body
            )
            return offer_id

    def delist(self, ref: ListingRef) -> None:
        if not ref.offer_id:
            raise EbayError("Listing has no offer ID stored — cannot withdraw")
        self._request(
            "POST", f"/sell/inventory/v1/offer/{ref.offer_id}/withdraw", json_body={}
        )

    def end_listing(self, listing_id: str, reason: str = "NotAvailable") -> None:
        """End a live listing, whatever created it.

        delist() withdraws an Inventory-API offer, which a listing made by
        hand on eBay hasn't got. EndFixedPriceItem works on the item id, so it
        covers both."""
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<EndFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
               f'<ItemID>{listing_id}</ItemID>'
               f'<EndingReason>{reason}</EndingReason>'
               '</EndFixedPriceItemRequest>')
        text = self._trading_call("EndFixedPriceItem", xml).text
        if "<ErrorCode>518</ErrorCode>" in text or "usage limit" in text.lower():
            raise EbayQuotaError("eBay daily call limit reached — end it later.")
        if _first(r"<Ack>(\w+)</Ack>", text) == "Failure":
            message = _first(r"<LongMessage>(.*?)</LongMessage>", text) or text[:300]
            # Already gone is the outcome we wanted anyway.
            if "ended" in message.lower() or "not active" in message.lower():
                return
            raise EbayError(f"Ending {listing_id} failed: {message}")

    def update_price(self, ref: ListingRef, price: Decimal) -> None:
        if not ref.offer_id:
            raise EbayError("Listing has no offer ID stored — cannot update price")
        offer = self._request("GET", f"/sell/inventory/v1/offer/{ref.offer_id}").json()
        offer["pricingSummary"]["price"]["value"] = f"{price:.2f}"
        # PUT offer requires the full offer body back
        for read_only in ("offerId", "status", "listing"):
            offer.pop(read_only, None)
        self._request("PUT", f"/sell/inventory/v1/offer/{ref.offer_id}", json_body=offer)

    def check_sales(self, since: datetime | None = None,
                    max_orders: int = 500) -> list[SaleEvent]:
        """Orders placed since `since`, one SaleEvent per line item.

        Paged: the endpoint caps at 50 an call, and a truncated list silently
        under-counts sales for anything reconciled from these events."""
        since = since or datetime(2020, 1, 1, tzinfo=timezone.utc)
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        orders = []
        offset = 0
        while offset < max_orders:
            resp = self._request(
                "GET",
                f"/sell/fulfillment/v1/order?filter=creationdate:%5B{stamp}..%5D"
                f"&limit=50&offset={offset}",
            )
            page = resp.json().get("orders", [])
            orders.extend(page)
            if len(page) < 50:
                break
            offset += 50

        events = []
        for order in orders:
            created = order.get("creationDate", "")
            try:
                sold_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
            except ValueError:
                sold_at = datetime.now(timezone.utc)
            for line in order.get("lineItems", []):
                total = line.get("total", {})
                # quantity matters: one line item can be several units, and
                # counting orders instead of units under-counts a sale of two.
                events.append(SaleEvent(
                    platform=Platform.EBAY,
                    listing_id=str(line.get("legacyItemId", "")),
                    sku=line.get("sku", ""),
                    sold_at=sold_at,
                    sale_price=Decimal(total["value"]) if total.get("value") else None,
                    order_id=order.get("orderId", ""),
                    quantity=int(line.get("quantity", 1) or 1),
                ))
        return events
