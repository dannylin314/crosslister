import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from app.config import EbaySettings
from app.models import Condition, Item, Platform
from app.platforms.base import ListingRef
from app.platforms.ebay import auth as ebay_auth
from app.platforms.ebay.adapter import (
    EbayAdapter,
    EbayError,
    build_inventory_item_payload,
    build_offer_payload,
    to_ebay_html,
)


def test_to_ebay_html_formats_line_breaks():
    out = to_ebay_html("Brand: Nike\nSize: M\n\nGreat condition")
    assert out == "Brand: Nike<br>Size: M<br><br>Great condition"


def test_to_ebay_html_escapes_and_handles_empty():
    assert to_ebay_html("a < b & c") == "a &lt; b &amp; c"
    assert to_ebay_html("") == ""


def test_to_ebay_html_keeps_apostrophes():
    # eBay shows &#x27; literally in its plain-text summary views
    assert to_ebay_html("Arc'teryx \"GTX\"") == "Arc'teryx \"GTX\""


def test_inventory_payload_description_is_html():
    item = make_item()
    item.description = "Line one\nLine two"
    payload = build_inventory_item_payload(item, ["u"])
    assert payload["product"]["description"] == "Line one<br>Line two"
from app.platforms.ebay.auth import EbayAuth
from app.platforms.ebay.categories import CategoryService
from app.routes.ebay import normalize_auth_code


# eBay codes contain ^ and #, which appear percent-encoded in the address bar.
RAW_CODE = "v^1.1#i^1#f^0#I^3#r^1#p^3#t^Ru4=="
ENCODED_CODE = "v%5E1.1%23i%5E1%23f%5E0%23I%5E3%23r%5E1%23p%5E3%23t%5ERu4%3D%3D"


def test_normalize_bare_decoded_code():
    assert normalize_auth_code(RAW_CODE) == RAW_CODE


def test_normalize_bare_encoded_code():
    assert normalize_auth_code(ENCODED_CODE) == RAW_CODE


def test_normalize_full_redirect_url():
    url = f"https://example.com/ebay/callback?code={ENCODED_CODE}&expires_in=299"
    assert normalize_auth_code(url) == RAW_CODE


def test_normalize_query_fragment():
    frag = f"isAuthSuccessful=true&code={ENCODED_CODE}&expires_in=299"
    assert normalize_auth_code(frag) == RAW_CODE


def test_normalize_strips_whitespace_and_handles_empty():
    assert normalize_auth_code(f"  {RAW_CODE}  ") == RAW_CODE
    assert normalize_auth_code("") == ""
    assert normalize_auth_code("   ") == ""


def make_settings(**overrides) -> EbaySettings:
    defaults = dict(
        client_id="client",
        client_secret="secret",
        redirect_uri="danny-ruName",
        environment="sandbox",
        fulfillment_policy_id="F1",
        payment_policy_id="P1",
        return_policy_id="R1",
        location_postcode="SW1A 1AA",
    )
    defaults.update(overrides)
    return EbaySettings(**defaults)


def make_item(**overrides) -> Item:
    item = Item(
        sku="CL-TEST01",
        title="Nike hoodie grey " + "x" * 80,  # longer than eBay's 80-char cap
        description="Worn twice",
        brand="Nike",
        category="mens-hoodies",
        size="M",
        colour="Grey",
        condition=Condition.VERY_GOOD,
        price=Decimal("25.00"),
        price_ebay=Decimal("27.50"),
        quantity=1,
    )
    for key, value in overrides.items():
        setattr(item, key, value)
    return item


# ---------- payload construction ----------

def test_inventory_payload():
    payload = build_inventory_item_payload(make_item(), ["https://eps.example/1.jpg"])
    title = payload["product"]["title"]
    assert len(title) <= 80                 # SEO title respects the 80-char cap
    assert title.startswith("Nike")         # brand-first for Cassini
    assert payload["product"]["imageUrls"] == ["https://eps.example/1.jpg"]
    assert payload["product"]["aspects"] == {
        "Brand": ["Nike"], "Size": ["M"], "Colour": ["Grey"], "Department": ["Men"],
        "Country/Region of Manufacture": ["Unknown"],  # no brand guessing
    }
    assert payload["condition"] == "USED_EXCELLENT"
    assert payload["availability"]["shipToLocationAvailability"]["quantity"] == 1


def test_seo_title_brand_first_and_appends_specifics():
    from app.platforms.ebay.adapter import seo_title
    # brand missing from the front gets prepended; colour/size appended if room
    item = make_item(title="Waterproof shell jacket", brand="The North Face",
                     colour="Black", material="Nylon", size="L")
    title = seo_title(item)
    assert title.startswith("The North Face")
    assert len(title) <= 80
    for kw in ("Black", "Nylon", "L"):
        assert kw in title


def test_seo_title_no_duplicate_brand_across_accents():
    from app.platforms.ebay.adapter import seo_title
    # brand "Pokémon" must not be prepended when the title already says "Pokemon"
    item = make_item(title="Pokemon TCG Card Electrode GX Hidden Fates",
                     brand="Pokémon", colour="", size="")
    title = seo_title(item)
    assert title.lower().count("pokemon") + title.lower().count("pokémon") == 1
    assert title.startswith("Pokemon")


def test_seo_title_strips_gimmick_words():
    from app.platforms.ebay.adapter import seo_title
    item = make_item(title="L@@K!! Nike hoodie WOW must-see", brand="Nike",
                     colour="", size="")
    title = seo_title(item)
    assert "L@@K" not in title and "WOW" not in title and "must-see" not in title.lower()
    assert "Nike hoodie" in title


def test_recommended_aspects_filled_when_derivable_only():
    from app.platforms.ebay.adapter import build_inventory_item_payload
    item = make_item(title="Nike full-zip hoodie", colour="Grey", material="Cotton")
    # a recommended aspect with a value present in the title -> filled;
    # a recommended aspect we can't determine -> left blank (not guessed).
    meta = {
        "Type": {"required": False, "values": ["Hoodie", "T-Shirt", "Jacket"]},
        "Pattern": {"required": False, "values": ["Solid", "Striped", "Camouflage"]},
        "Sleeve Length": {"required": False, "values": ["Long Sleeve", "Short Sleeve"]},
    }
    aspects = build_inventory_item_payload(item, ["u"], meta)["product"]["aspects"]
    assert aspects["Type"] == ["Hoodie"]          # matched from the title
    assert "Pattern" not in aspects               # not derivable -> skipped
    assert "Sleeve Length" not in aspects
    assert aspects["Material"] == ["Cotton"]      # base aspect from item field


def test_build_aspects_omits_brand_when_unknown_on_reoptimise():
    from app.platforms.ebay.adapter import build_item_aspects
    item = make_item(brand="", title="Pokemon TCG Grookey Promo Card")
    # publish default stamps Unbranded; re-optimise must NOT (would be wrong)
    assert build_item_aspects(item)["Brand"] == ["Unbranded"]
    assert "Brand" not in build_item_aspects(item, default_brand=False)


def test_required_aspect_always_filled_even_when_guessed():
    from app.platforms.ebay.adapter import build_inventory_item_payload
    item = make_item(title="Mystery garment", colour="", size="")
    meta = {"Style": {"required": True, "values": ["Casual", "Formal"]}}
    aspects = build_inventory_item_payload(item, ["u"], meta)["product"]["aspects"]
    assert aspects["Style"]  # required -> gets a valid fallback, never omitted


def test_reoptimise_specifics_neutral_fallback_and_no_bleed():
    from app.platforms.ebay.adapter import build_item_aspects
    # a silver necklace: required aspects get a NEUTRAL value (not "Agate"), the
    # colour "Silver" must NOT bleed into stone/diamond aspects, and recommended
    # aspects we can't determine are left blank.
    item = make_item(title="Monica Vinader Sterling Silver Necklace",
                     brand="Monica Vinader", colour="Silver", material="Silver",
                     size="", category="")
    meta = {
        "Main Stone": {"required": True, "values": ["Agate", "Diamond", "No Stone"]},
        "Main Stone Colour": {"required": False, "values": ["Silver", "Gold"]},
        "Diamond Colour Grade": {"required": False, "values": ["Silver", "D"]},
        "Type": {"required": False, "values": ["Necklace", "Ring"]},
    }
    a = build_item_aspects(item, meta, default_brand=False, fill_required=True)
    assert a["Main Stone"] == ["No Stone"]  # neutral chosen over "Agate"
    assert "Main Stone Colour" not in a and "Diamond Colour Grade" not in a  # no bleed
    assert a["Type"] == ["Necklace"]        # a real, in-text match still lands
    assert a["Colour"] == ["Silver"] and a["Material"] == ["Silver"]


def test_aspect_match_is_accent_insensitive():
    from app.platforms.ebay.adapter import build_item_aspects
    # "Pokemon TCG" in the title must fill the required "Game" aspect whose eBay
    # allowed value is accented "Pokémon TCG" — else it wrongly falls back.
    item = make_item(title="Pokemon TCG Card Electrode GX Hidden Fates",
                     brand="Pokémon", colour="", size="", category="")
    meta = {"Game": {"required": True, "values": ["Magic: The Gathering", "Pokémon TCG"]}}
    a = build_item_aspects(item, meta, default_brand=False, fill_required=True)
    assert a["Game"] == ["Pokémon TCG"]


def test_inventory_payload_fills_uk_shoe_size():
    item = make_item(category="Men > Shoes > Trainers", size="UK 12")
    payload = build_inventory_item_payload(
        item, ["u"], required_aspects=["Brand", "UK Shoe Size", "Colour", "Department"])
    aspects = payload["product"]["aspects"]
    assert aspects["UK Shoe Size"] == ["12"]      # cleaned from "UK 12"
    assert aspects["Brand"] == ["Nike"]
    assert aspects["Department"] == ["Men"]


def test_active_listing_ids_parses_and_paginates():
    from app.platforms.ebay.adapter import EbayAdapter

    class Resp:
        def __init__(self, text): self.text = text
    pages = {
        1: Resp("<Ack>Success</Ack><TotalNumberOfPages>2</TotalNumberOfPages>"
                "<ActiveList><Item><ItemID>111</ItemID></Item>"
                "<Item><ItemID>222</ItemID></Item></ActiveList>"),
        2: Resp("<Ack>Success</Ack><TotalNumberOfPages>2</TotalNumberOfPages>"
                "<ActiveList><Item><ItemID>333</ItemID></Item></ActiveList>"),
    }
    calls = []
    adapter = EbayAdapter.__new__(EbayAdapter)

    def fake_call(name, xml):
        assert name == "GetMyeBaySelling"
        import re as _re
        page = int(_re.search(r"<PageNumber>(\d+)</PageNumber>", xml).group(1))
        calls.append(page)
        return pages[page]
    adapter._trading_call = fake_call

    ids = adapter.active_listing_ids()
    assert ids == {"111", "222", "333"}
    assert calls == [1, 2]        # one sweep across both pages, not per-listing


def test_update_quantity_routes_by_listing_kind():
    from app.platforms.ebay.adapter import EbayAdapter
    adapter = EbayAdapter.__new__(EbayAdapter)  # skip httpx/__init__
    calls = {}
    adapter._request = lambda *a, **k: calls.setdefault("inventory", True)
    adapter._trading_quantity_sold = lambda lid: 1
    adapter._trading_set_quantity = lambda lid, total: calls.update(trading=(lid, total))

    # imported listing (no offer_id) -> Trading ReviseInventoryStatus, keyed by
    # ItemID; total = eBay-sold (1) + wanted-available (2) = 3
    adapter.update_quantity("CL-X", 2, offer_id="", listing_id="ITM1")
    assert calls == {"trading": ("ITM1", 3)}

    # our listing (offer_id set) -> fast Inventory-API endpoint
    calls.clear()
    adapter.update_quantity("CL-X", 2, offer_id="OF1", listing_id="ITM1")
    assert calls == {"inventory": True}


def test_offer_payload_enables_best_offer():
    payload = build_offer_payload(
        make_item(), "31580", make_settings(best_offer=True),
        {"fulfillment": "F1", "payment": "P1", "return": "R1"})
    assert payload["listingPolicies"]["bestOfferTerms"] == {"bestOfferEnabled": True}


def test_inventory_payload_department_from_category():
    # eBay requires Department for clothing; derive it from the Vinted crumb
    assert build_inventory_item_payload(
        make_item(category="Women > Clothing > Dresses"), ["u"]
    )["product"]["aspects"]["Department"] == ["Women"]
    assert build_inventory_item_payload(
        make_item(category="Unisex > Accessories"), ["u"]
    )["product"]["aspects"]["Department"] == ["Unisex Adults"]


def test_inventory_payload_defaults_brand_and_omits_unknown_department():
    payload = build_inventory_item_payload(
        make_item(brand="", size="", colour="", category=""), ["u"]
    )
    # Brand falls back to Unbranded; origin to Unknown when brand is unknown
    assert payload["product"]["aspects"] == {
        "Brand": ["Unbranded"], "Country/Region of Manufacture": ["Unknown"]}


def test_country_of_origin_no_brand_guess_but_override_works():
    from app.platforms.ebay.adapter import country_of_origin_for
    # no guessing from brand any more — neutral Unknown unless set per item
    assert country_of_origin_for(make_item(brand="Arc'teryx")) == "Unknown"
    assert country_of_origin_for(make_item(brand="Calvin Klein")) == "Unknown"
    assert country_of_origin_for(
        make_item(brand="Nike", country_of_origin="Cambodia")) == "Cambodia"


def test_condition_mapping_all_covered():
    for cond in Condition:
        payload = build_inventory_item_payload(make_item(condition=cond), ["u"])
        assert payload["condition"]


def test_offer_payload_uses_ebay_price_override():
    payload = build_offer_payload(
        make_item(), "31580", make_settings(),
        {"fulfillment": "F1", "payment": "P1", "return": "R1"},
    )
    assert payload["pricingSummary"]["price"] == {"value": "27.50", "currency": "GBP"}
    assert payload["marketplaceId"] == "EBAY_GB"
    assert payload["categoryId"] == "31580"
    assert payload["listingPolicies"]["fulfillmentPolicyId"] == "F1"
    assert payload["merchantLocationKey"] == "HOME"


def test_offer_payload_falls_back_to_base_price():
    payload = build_offer_payload(
        make_item(price_ebay=None), "31580", make_settings(),
        {"fulfillment": "F1", "payment": "P1", "return": "R1"},
    )
    assert payload["pricingSummary"]["price"]["value"] == "25.00"


# ---------- auth ----------

def token_response(**extra):
    body = {"access_token": "AT", "expires_in": 7200,
            "refresh_token": "RT", "refresh_token_expires_in": 47304000}
    body.update(extra)
    return httpx.Response(200, json=body)


def test_exchange_code_persists_tokens(data_dir):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.path == "/identity/v1/oauth2/token"
        assert request.headers["Authorization"].startswith("Basic ")
        return token_response()

    auth = EbayAuth(make_settings(), transport=httpx.MockTransport(handler))
    auth.exchange_code("the-code")
    assert auth.connected
    # tokens live in a per-seller slot: one keyset can serve several accounts
    stored = json.loads(ebay_auth.token_store_path().read_text())
    slot = stored["accounts"][ebay_auth.PENDING]
    assert slot["refresh_token"] == "RT"

    # a fresh instance picks the tokens up from disk and reuses the cached access token
    auth2 = EbayAuth(make_settings(), transport=httpx.MockTransport(handler))
    assert auth2.access_token() == "AT"
    assert len(calls) == 1


def test_access_token_refreshes_when_expired(data_dir):
    def handler(request):
        assert b"grant_type=refresh_token" in request.content
        return token_response(access_token="AT2")

    ebay_auth.token_store_path().parent.mkdir(parents=True, exist_ok=True)
    ebay_auth.token_store_path().write_text(json.dumps({
        "refresh_token": "RT", "access_token": "OLD", "access_token_expires_at": 0,
    }))
    auth = EbayAuth(make_settings(), transport=httpx.MockTransport(handler))
    assert auth.access_token() == "AT2"


def test_consent_url_contains_scopes():
    url = EbayAuth(make_settings()).consent_url()
    assert url.startswith("https://auth.sandbox.ebay.com/oauth2/authorize?")
    assert "sell.inventory" in url and "client_id=client" in url


# ---------- adapter publish/delist flow ----------

@pytest.fixture()
def connected_auth(data_dir):
    ebay_auth.token_store_path().parent.mkdir(parents=True, exist_ok=True)
    ebay_auth.token_store_path().write_text(json.dumps({
        "refresh_token": "RT", "access_token": "AT",
        "access_token_expires_at": 9999999999,
    }))
    return EbayAuth(make_settings(), transport=httpx.MockTransport(
        lambda r: token_response()
    ))


def add_photo_on_disk(item: Item, data_dir):
    from app import media
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (700, 700), "green").save(buf, format="PNG")
    processed = media.process_photo(item.sku, buf.getvalue(), "test.png")
    from app.models import Photo
    item.photos.append(Photo(
        filename=processed.filename,
        original_filename=processed.original_filename,
        position=0,
    ))


def test_publish_flow(connected_auth, data_dir):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/ws/api.dll":
            return httpx.Response(200, text=
                "<UploadSiteHostedPicturesResponse><SiteHostedPictureDetails>"
                "<FullURL>https://i.ebayimg.sandbox.ebay.com/abc.jpg</FullURL>"
                "</SiteHostedPictureDetails></UploadSiteHostedPicturesResponse>")
        if request.url.path == "/sell/inventory/v1/location/HOME":
            return httpx.Response(200, json={})
        if request.url.path == "/sell/inventory/v1/inventory_item/CL-TEST01":
            body = json.loads(request.content)
            assert body["product"]["imageUrls"] == ["https://i.ebayimg.sandbox.ebay.com/abc.jpg"]
            return httpx.Response(204)
        if request.url.path == "/sell/inventory/v1/offer" and request.method == "POST":
            return httpx.Response(201, json={"offerId": "OFFER9"})
        if request.url.path == "/sell/inventory/v1/offer/OFFER9/publish":
            return httpx.Response(200, json={"listingId": "110555"})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(),
                          transport=httpx.MockTransport(handler))
    item = make_item()
    add_photo_on_disk(item, data_dir)
    ref = adapter.publish(item, category_id="31580")

    assert ref.listing_id == "110555"
    assert ref.offer_id == "OFFER9"
    assert "sandbox.ebay.co.uk/itm/110555" in ref.url
    assert "POST /sell/inventory/v1/offer/OFFER9/publish" in seen


def test_publish_reuses_existing_offer_on_retry(connected_auth, data_dir):
    """A prior publish that failed after offer creation must not dead-end the
    retry on 'Offer entity already exists' — the offer is looked up and reused."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/ws/api.dll":
            return httpx.Response(200, text=
                "<r><FullURL>https://i.ebayimg.sandbox.ebay.com/abc.jpg</FullURL></r>")
        if request.url.path == "/sell/inventory/v1/location/HOME":
            return httpx.Response(200, json={})
        if request.url.path == "/sell/inventory/v1/inventory_item/CL-TEST01":
            return httpx.Response(204)
        if request.url.path == "/sell/inventory/v1/offer" and request.method == "POST":
            return httpx.Response(400, json={"errors": [{"errorId": 25002,
                "message": "A user error has occurred. Offer entity already exists."}]})
        if request.url.path == "/sell/inventory/v1/offer" and request.method == "GET":
            assert request.url.params.get("sku") == "CL-TEST01"
            return httpx.Response(200, json={"offers": [{"offerId": "OFFER9"}]})
        if request.url.path == "/sell/inventory/v1/offer/OFFER9" and request.method == "PUT":
            return httpx.Response(204)
        if request.url.path == "/sell/inventory/v1/offer/OFFER9/publish":
            return httpx.Response(200, json={"listingId": "110555"})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(),
                          transport=httpx.MockTransport(handler))
    item = make_item()
    add_photo_on_disk(item, data_dir)
    ref = adapter.publish(item, category_id="31580")

    assert ref.listing_id == "110555"
    assert ref.offer_id == "OFFER9"
    assert "GET /sell/inventory/v1/offer" in seen
    assert "PUT /sell/inventory/v1/offer/OFFER9" in seen


def test_publish_requires_photos_and_category(connected_auth):
    adapter = EbayAdapter(connected_auth, make_settings(),
                          transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(EbayError, match="no photos"):
        adapter.publish(make_item(), category_id="31580")


def test_promote_creates_campaign_and_ad(connected_auth, data_dir):
    seen = []

    def handler(request):
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "GET":
            return httpx.Response(200, json={"campaigns": []})
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "POST":
            body = json.loads(request.content)
            assert body["fundingStrategy"]["fundingModel"] == "COST_PER_SALE"
            return httpx.Response(
                201, headers={"location": "/sell/marketing/v1/ad_campaign/CAMP1"}, json={})
        if request.url.path.endswith("/create_ads_by_inventory_reference"):
            body = json.loads(request.content)
            assert body["bidPercentage"] == "2.0"
            assert body["inventoryReferenceId"] == "CL-TEST01"
            return httpx.Response(200, json={"ads": []})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(promote=True),
                          transport=httpx.MockTransport(handler))
    adapter.promote("CL-TEST01", 2.0)
    assert "POST /sell/marketing/v1/ad_campaign" in seen
    assert any("create_ads_by_inventory_reference" in s for s in seen)


def test_promote_updates_existing_ad(connected_auth, data_dir):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "GET":
            return httpx.Response(200, json={"campaigns": [
                {"campaignId": "CAMP1", "campaignName": "CrossLister Promoted"}]})
        if request.url.path.endswith("/create_ads_by_inventory_reference"):
            return httpx.Response(400, json={"errors": [{"message": "Ad already exists"}]})
        if request.url.path.endswith("/update_ads_bid_by_inventory_reference"):
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(promote=True),
                          transport=httpx.MockTransport(handler))
    adapter.promote("CL-TEST01", 2.0)  # must not raise
    assert any("update_ads_bid_by_inventory_reference" in s for s in seen)


def test_promote_falls_back_to_listing_id_for_trading_api(connected_auth, data_dir):
    # Trading-API listings have no inventory item: create-by-inventory-reference
    # returns HTTP 200 with errorId 35049 IN THE BODY. We must detect that (not
    # treat it as success) and promote by listing id instead.
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "GET":
            return httpx.Response(200, json={"campaigns": [
                {"campaignId": "CAMP1", "campaignName": "CrossLister Promoted"}]})
        if request.url.path.endswith("/create_ads_by_inventory_reference"):
            return httpx.Response(200, json={"ads": None, "errors": [
                {"errorId": 35049, "message": "inventory reference ... was not found."}]})
        if request.url.path.endswith("/bulk_create_ads_by_listing_id"):
            return httpx.Response(207, json={"responses": [
                {"statusCode": 200, "listingId": "556677", "adId": "AD1"}]})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(promote=True),
                          transport=httpx.MockTransport(handler))
    adapter.promote("CL-TRADE01", 2.0, listing_id="556677")  # must not raise
    assert any("bulk_create_ads_by_listing_id" in s for s in seen)


def test_promote_dynamic_campaign_omits_bid_percentage(connected_auth, data_dir):
    # DYNAMIC campaigns reject a bidPercentage (error 35010) — the app must not
    # send one; eBay sets the rate (capped in Seller Hub).
    bodies = []

    def handler(request):
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "GET":
            return httpx.Response(200, json={"campaigns": [
                {"campaignId": "CAMP1", "campaignName": "CrossLister Promoted"}]})
        if request.url.path == "/sell/marketing/v1/ad_campaign/CAMP1" and request.method == "GET":
            return httpx.Response(200, json={"fundingStrategy": {"adRateStrategy": "DYNAMIC"}})
        if request.url.path.endswith("/create_ads_by_inventory_reference"):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"ads": [{"adId": "A1"}]})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(promote=True),
                          transport=httpx.MockTransport(handler))
    adapter.promote("CL-DYN01", 2.0)  # must not raise
    assert bodies and "bidPercentage" not in bodies[0]
    assert bodies[0]["inventoryReferenceId"] == "CL-DYN01"


def test_promote_raises_on_real_failure(connected_auth, data_dir):
    # a genuine error in the 200 body must surface, not be swallowed as success
    def handler(request):
        if request.url.path == "/sell/marketing/v1/ad_campaign" and request.method == "GET":
            return httpx.Response(200, json={"campaigns": [
                {"campaignId": "CAMP1", "campaignName": "CrossLister Promoted"}]})
        if request.url.path.endswith("/create_ads_by_inventory_reference"):
            return httpx.Response(200, json={"ads": None, "errors": [
                {"errorId": 35001, "message": "Listing is not eligible for promotion."}]})
        return httpx.Response(404, json={"path": request.url.path})

    adapter = EbayAdapter(connected_auth, make_settings(promote=True),
                          transport=httpx.MockTransport(handler))
    with pytest.raises(EbayError):
        adapter.promote("CL-BAD01", 2.0)


def test_delist_withdraws_offer(connected_auth):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"listingId": "110555"})

    adapter = EbayAdapter(connected_auth, make_settings(),
                          transport=httpx.MockTransport(handler))
    adapter.delist(ListingRef(platform=Platform.EBAY, listing_id="110555",
                              offer_id="OFFER9"))
    assert seen == ["/sell/inventory/v1/offer/OFFER9/withdraw"]


def test_check_sales_parses_orders(connected_auth):
    def handler(request):
        assert request.url.path == "/sell/fulfillment/v1/order"
        return httpx.Response(200, json={"orders": [{
            "orderId": "ORD-1",
            "creationDate": "2026-07-03T10:00:00.000Z",
            "lineItems": [{"sku": "CL-TEST01", "legacyItemId": "110555",
                           "total": {"value": "27.50", "currency": "GBP"}}],
        }]})

    adapter = EbayAdapter(connected_auth, make_settings(),
                          transport=httpx.MockTransport(handler))
    events = adapter.check_sales(datetime(2026, 7, 1, tzinfo=timezone.utc))
    assert len(events) == 1
    assert events[0].sku == "CL-TEST01"
    assert events[0].sale_price == Decimal("27.50")
    assert events[0].order_id == "ORD-1"


# ---------- category suggestions ----------

def test_category_suggestions_cached(data_dir):
    calls = {"n": 0}

    def handler(request):
        if request.url.path == "/identity/v1/oauth2/token":
            return token_response()
        calls["n"] += 1
        if "get_default_category_tree_id" in request.url.path:
            return httpx.Response(200, json={"categoryTreeId": "3"})
        return httpx.Response(200, json={"categorySuggestions": [{
            "category": {"categoryId": "155183", "categoryName": "Hoodies & Sweatshirts"},
            "categoryTreeNodeAncestors": [
                {"categoryName": "Men's Clothing"}, {"categoryName": "Clothes, Shoes & Accessories"},
            ],
        }]})

    transport = httpx.MockTransport(handler)
    auth = EbayAuth(make_settings(), transport=transport)
    service = CategoryService(auth, transport=transport)

    first = service.suggest("nike hoodie")
    assert first[0]["id"] == "155183"
    assert first[0]["path"] == "Clothes, Shoes & Accessories > Men's Clothing > Hoodies & Sweatshirts"

    http_calls_after_first = calls["n"]
    second = service.suggest("nike hoodie")
    assert second == first
    assert calls["n"] == http_calls_after_first  # served from disk cache


def test_a_category_can_override_the_condition():
    """Some categories reject our default condition. The payload takes an
    override so a caller can send what that category actually accepts."""
    from app.models import Condition, Item
    from app.platforms.ebay.adapter import build_inventory_item_payload

    item = Item(sku="CL-COND", title="A thing", condition=Condition.GOOD)
    assert build_inventory_item_payload(
        item, ["http://img"])["condition"] == "USED_EXCELLENT"
    assert build_inventory_item_payload(
        item, ["http://img"], condition="NEW")["condition"] == "NEW"


def test_trading_cards_are_not_given_a_condition_the_api_rejects():
    """eBay wants "Ungraded" (4000) for cards, but the Inventory API enum has
    no such value — sending it fails with "Could not serialize field
    [condition]", which is worse than the honest 25059."""
    from app.platforms.ebay.adapter import CATEGORY_CONDITIONS

    assert "183454" not in CATEGORY_CONDITIONS


# ---------- publishing into categories with their own rules ----------

def test_a_size_outside_the_categorys_list_is_fitted_to_it():
    """Some categories publish a closed list and reject custom values:
    "no longer support custom values for Size"."""
    from app.models import Item
    from app.platforms.ebay.adapter import build_item_aspects

    item = Item(sku="CL-SZ", title="Chino shorts", size="W33")
    meta = {"Size": {"required": True, "values": ["32", "33", "34"]}}
    assert build_item_aspects(item, meta)["Size"] == ["33"]


def test_a_size_the_category_does_allow_is_left_alone():
    from app.models import Item
    from app.platforms.ebay.adapter import build_item_aspects

    item = Item(sku="CL-SZ2", title="Tee", size="Medium")
    meta = {"Size": {"required": True, "values": ["Small", "Medium", "Large"]}}
    assert build_item_aspects(item, meta)["Size"] == ["Medium"]


def test_a_size_that_fits_nothing_is_dropped_rather_than_rejected():
    """Sending a value the category refuses fails the whole publish; leaving
    the aspect off does not."""
    from app.models import Item
    from app.platforms.ebay.adapter import build_item_aspects

    item = Item(sku="CL-SZ3", title="Odd thing", size="One size fits all")
    meta = {"Size": {"required": False, "values": ["Small", "Medium"]}}
    assert "Size" not in build_item_aspects(item, meta, fill_required=False)


def test_a_category_with_no_list_keeps_our_own_value():
    from app.models import Item
    from app.platforms.ebay.adapter import build_item_aspects

    item = Item(sku="CL-SZ4", title="Shorts", size="W33")
    assert build_item_aspects(item, {})["Size"] == ["W33"]


def test_condition_descriptors_reach_the_payload():
    """Card categories reject a publish without Card Condition (40001)."""
    from app.models import Condition, Item
    from app.platforms.ebay.adapter import build_inventory_item_payload

    item = Item(sku="CL-CARD2", title="A holo rare", condition=Condition.GOOD)
    body = build_inventory_item_payload(
        item, ["http://img"], condition="USED_VERY_GOOD",
        condition_descriptors=[{"name": "40001", "values": ["400010"]}])
    assert body["condition"] == "USED_VERY_GOOD"
    assert body["conditionDescriptors"] == [{"name": "40001", "values": ["400010"]}]


def test_no_descriptors_means_the_key_is_absent():
    """An empty conditionDescriptors is itself a rejection."""
    from app.models import Item
    from app.platforms.ebay.adapter import build_inventory_item_payload

    from app.models import Condition

    body = build_inventory_item_payload(
        Item(sku="CL-ND", title="A thing", condition=Condition.GOOD),
        ["http://img"])
    assert "conditionDescriptors" not in body
