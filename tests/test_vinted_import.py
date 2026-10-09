import io
from datetime import timedelta
from decimal import Decimal

import pytest

from PIL import Image
from sqlalchemy import select

from app.models import Condition, Item, ItemStatus, Listing, ListingStatus, Platform
from app.models import utcnow
from app.vinted_import import (
    apply_item_details,
    apply_listing_age,
    check_item_http,
    check_sold_http,
    parse_relative_age,
    clean_description,
    condition_from_text,
    mark_vinted_sold,
    needs_details,
    parcel_size_for,
    parse_description_attributes,
    parse_price,
    refresh_item_from_details,
    sync_wardrobe,
    vinted_colour,
)


# ---------- days listed, from Vinted's own "Uploaded" line ----------

def _page_with_upload(value: str, sold: bool = False) -> str:
    """An item page carrying Vinted's embedded upload_date JSON (escaped, as
    they actually stream it)."""
    marker = ('<div data-testid="item-status--content">Sold</div>' if sold else "")
    blob = ('{\\"type\\":\\"text\\",\\"code\\":\\"upload_date\\",'
            '\\"data\\":{\\"title\\":\\"Uploaded\\",'
            '\\"value\\":\\"' + value + '\\"}}')
    return marker + blob + "x" * 25000


@pytest.mark.parametrize("phrase,days,tol", [
    ("a few seconds ago", 0, 1),
    ("32 minutes ago", 0, 1),
    ("an hour ago", 0, 1),
    ("a day ago", 1, 1),
    ("yesterday", 1, 1),
    ("6 days ago", 6, 1),
    ("a week ago", 7, 3),
    ("3 weeks ago", 21, 3),
    ("a month ago", 30, 15),
    ("5 months ago", 150, 15),
    ("a year ago", 365, 180),
])
def test_relative_age_phrases(phrase, days, tol):
    assert parse_relative_age(phrase) == (days, tol)


@pytest.mark.parametrize("phrase,days,tol", [
    ("37 min ago", 0, 1),      # Vinted abbreviates recent times…
    ("2 h ago", 0, 1),
    ("5 s ago", 0, 1),
    ("1 d ago", 1, 1),
    ("3 w ago", 21, 3),
    ("2 mo ago", 60, 15),
    ("1 yr ago", 365, 180),
])
def test_abbreviated_age_phrases(phrase, days, tol):
    """…and spells the older ones out. Both appear on live item pages."""
    assert parse_relative_age(phrase) == (days, tol)


@pytest.mark.parametrize("junk", ["", "Uploaded", "soon", "ages ago", "3 fortnights ago"])
def test_unparseable_phrases_are_not_guessed(junk):
    assert parse_relative_age(junk) is None


def test_age_and_sold_status_come_from_one_fetch(session):
    result = check_item_http("u", fetch_text=lambda u: _page_with_upload("3 weeks ago"))
    assert result == {"status": "active", "age": (21, 3)}
    sold = check_item_http("u", fetch_text=lambda u: _page_with_upload("a week ago", sold=True))
    assert sold["status"] == "sold" and sold["age"] == (7, 3)


def test_a_blocked_page_yields_no_age(session):
    blocked = check_item_http("u", fetch_text=lambda u: "You are rate limited")
    assert blocked == {"status": "unknown", "age": None}


def test_listed_at_is_corrected_from_vinted(session):
    """The failure this fixes: an imported item is stamped 'listed today', so
    the Days column reads 0 for something that's been up for weeks."""
    item = Item(sku="CL-AGE001", title="Imported today", status=ItemStatus.LISTED,
                listed_at=utcnow())
    session.add(item)
    session.flush()
    assert item.days_listed == 0

    assert apply_listing_age(session, item, (21, 3)) is True
    assert item.days_listed == 21


def test_a_more_precise_date_we_already_have_is_kept(session):
    """We published it ourselves 8 days ago; Vinted says "a week ago" (7 +/-3).
    That agrees — so don't rewrite an exact timestamp with a rounded one."""
    exact = utcnow() - timedelta(days=8)
    item = Item(sku="CL-AGE002", title="Published here", status=ItemStatus.LISTED,
                listed_at=exact)
    session.add(item)
    session.flush()

    assert apply_listing_age(session, item, (7, 3)) is False
    assert item.listed_at == exact


def test_a_relist_moves_the_date_forward(session):
    """After a relist Vinted's date is the NEW listing's — younger than ours."""
    item = Item(sku="CL-AGE003", title="Relisted", status=ItemStatus.LISTED,
                listed_at=utcnow() - timedelta(days=60))
    session.add(item)
    session.flush()

    assert apply_listing_age(session, item, (1, 1)) is True
    assert item.days_listed == 1


def test_no_age_leaves_the_item_alone(session):
    stamp = utcnow() - timedelta(days=5)
    item = Item(sku="CL-AGE004", title="Unknown age", status=ItemStatus.LISTED,
                listed_at=stamp)
    session.add(item)
    session.flush()

    assert apply_listing_age(session, item, None) is False
    assert item.listed_at == stamp


def test_import_clears_hidden_when_the_listing_is_gone_from_the_wardrobe(session):
    """A listing that vanished from the wardrobe can't still be 'hidden'."""
    item = Item(sku="CL-HID001", title="Nike hoodie grey", status=ItemStatus.LISTED,
                hidden=True, quantity=1)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="500", status=ListingStatus.ACTIVE))
    session.flush()

    # two clean scrapes of the same wardrobe with listing 500 absent: the
    # first is only a note, the second is what ends it
    elsewhere = [{"id": "600", "title": "Something else",
                  "price": "£5.00", "url": "u", "img": "",
                  "details": {"title": "Something else"}}]
    sync_wardrobe(session, elsewhere, fetch_bytes=lambda url: b"")
    sync_wardrobe(session, elsewhere, fetch_bytes=lambda url: b"")

    assert item.hidden is False
    assert item.status == ItemStatus.UNLISTED


def test_import_keeps_hidden_for_a_listing_still_in_the_wardrobe(session):
    raw = [{"id": "700", "title": "Nike hoodie grey", "price": "£25.00",
            "url": "u", "img": "", "hidden": True,
            "details": {"title": "Nike hoodie grey", "price": "£25.00"}}]
    sync_wardrobe(session, raw, fetch_bytes=lambda url: b"")
    item = session.scalar(select(Item).where(Item.title == "Nike hoodie grey"))
    assert item.hidden is True          # genuinely hidden on Vinted right now

    sync_wardrobe(session, raw, fetch_bytes=lambda url: b"")
    assert item.hidden is True          # a re-import doesn't lose it


def test_mark_vinted_sold_clears_hidden(session):
    item = Item(sku="CL-HID002", title="Sold one", status=ItemStatus.LISTED,
                hidden=True, quantity=1)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="800", status=ListingStatus.ACTIVE))
    session.flush()

    assert mark_vinted_sold(session, item) is True
    assert item.hidden is False


def test_parcel_size_for():
    assert parcel_size_for(Item(category="Men > Clothing > T-shirts")) == "Small"
    assert parcel_size_for(Item(category="Men > Clothing > Coats & jackets")) == "Large"
    assert parcel_size_for(Item(category="Women > Clothing > Jumpers")) == "Medium"
    assert parcel_size_for(Item(category="")) == "Medium"


def test_vinted_colour_maps_to_palette():
    assert vinted_colour("Assorted") == "Multi"
    assert vinted_colour("multicolour") == "Multi"
    assert vinted_colour("Various") == "Multi"
    assert vinted_colour("White") == "White"  # real palette colours pass through
    assert vinted_colour("") == ""


def _page(sold: bool, big: bool = True) -> str:
    marker = ('<div data-testid="item-status--content">Sold</div>' if sold else "")
    return marker + ("x" * 25000 if big else "x" * 100)


def test_check_sold_http_detects_sold():
    assert check_sold_http("u", fetch_text=lambda u: _page(sold=True)) == "sold"


def test_check_sold_http_detects_active():
    assert check_sold_http("u", fetch_text=lambda u: _page(sold=False)) == "active"


def test_check_sold_http_detects_in_progress():
    page = ('<div data-testid="item-status--content">Check in progress</div>'
            + "x" * 25000)
    assert check_sold_http("u", fetch_text=lambda u: page) == "in_progress"


def test_check_sold_http_rate_limit_is_unknown():
    # a short block page must never be read as sold or active
    block = "You are rate limited"
    assert check_sold_http("u", fetch_text=lambda u: block) == "unknown"


def test_check_sold_http_truncated_page_is_unknown():
    # a tiny/truncated page with no marker is not confidently "active"
    assert check_sold_http("u", fetch_text=lambda u: _page(sold=False, big=False)) == "unknown"


def test_check_sold_http_fetch_error_is_unknown():
    def boom(u):
        raise RuntimeError("network")
    assert check_sold_http("u", fetch_text=boom) == "unknown"


def png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (700, 700), "purple").save(buf, format="PNG")
    return buf.getvalue()


def fake_fetch(url: str) -> bytes:
    return png_bytes()


RAW = [
    {"id": "111", "url": "https://www.vinted.co.uk/items/111", "title": "Levi jeans",
     "price": "22.00", "img": "https://images.vinted.net/a.jpg", "sold": False},
    {"id": "222", "url": "https://www.vinted.co.uk/items/222", "title": "Nike tee",
     "price": "8.50", "img": "https://images.vinted.net/b.jpg", "sold": True},
]


def test_parse_price():
    assert parse_price("12.50") == Decimal("12.50")
    assert parse_price("£1,250.00") == Decimal("1250.00")
    assert parse_price("") == Decimal("0.00")
    assert parse_price("Sold") == Decimal("0.00")


def test_sync_creates_items_and_listings(session):
    stats = sync_wardrobe(session, RAW, fetch_bytes=fake_fetch)
    session.commit()
    assert stats["imported"] == 2

    items = session.scalars(select(Item)).all()
    assert len(items) == 2
    active = next(i for i in items if i.title == "Levi jeans")
    sold = next(i for i in items if i.title == "Nike tee")
    assert active.status == ItemStatus.LISTED
    assert active.price == Decimal("22.00")
    assert len(active.photos) == 1
    assert sold.status == ItemStatus.SOLD
    assert sold.sold_at is not None

    listings = session.scalars(select(Listing)).all()
    assert {l.platform_listing_id: l.status for l in listings} == {
        "111": ListingStatus.ACTIVE, "222": ListingStatus.SOLD,
    }


def test_sync_is_idempotent_and_detects_new_sales(session):
    sync_wardrobe(session, RAW, fetch_bytes=fake_fetch)
    session.commit()

    # re-import: 111 has now sold
    updated_raw = [dict(RAW[0], sold=True), RAW[1]]
    stats = sync_wardrobe(session, updated_raw, fetch_bytes=fake_fetch)
    session.commit()

    assert stats["imported"] == 0
    assert stats["marked_sold"] == 1
    assert len(session.scalars(select(Item)).all()) == 2  # no duplicates
    listing = session.scalar(select(Listing).where(Listing.platform_listing_id == "111"))
    assert listing.status == ListingStatus.SOLD
    item = session.get(Item, listing.item_id)
    assert item.status == ItemStatus.SOLD


def test_junk_listing_is_skipped(session):
    # a hidden/reserved listing that scrapes as junk (no real title, no photos)
    junk = {"id": "999", "url": "https://www.vinted.co.uk/items/999",
            "title": ", £0.00", "price": "", "img": "", "sold": False}
    stats = sync_wardrobe(session, [junk], fetch_bytes=fake_fetch)
    session.commit()
    assert stats["skipped"] == 1
    assert stats["imported"] == 0
    assert session.scalars(select(Item)).all() == []


def test_sync_marks_and_clears_hidden(session):
    # first sync: item 111 is hidden on Vinted
    hidden_raw = [dict(RAW[0], hidden=True)]
    sync_wardrobe(session, hidden_raw, fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalar(select(Item).where(Item.title == "Levi jeans"))
    assert item.hidden is True

    # re-sync once it's been unhidden: the flag clears
    sync_wardrobe(session, [dict(RAW[0], hidden=False)], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert item.hidden is False


def test_sync_reconciles_deleted_listings(session):
    # import two active items
    sync_wardrobe(session, [dict(RAW[0], sold=False),
                            dict(RAW[1], sold=False)], fetch_bytes=fake_fetch)
    session.commit()
    gone = session.scalar(select(Item).where(Item.title == "Levi jeans"))  # id 111
    assert gone.status == ItemStatus.LISTED

    # next import: item 111 is no longer in the wardrobe (deleted on Vinted)
    # a listing must be missing from TWO scrapes before it counts as gone -
    # one absence is what a hidden or restricted account looks like
    first = sync_wardrobe(session, [dict(RAW[1], sold=False)], fetch_bytes=fake_fetch)
    assert first["removed"] == 0
    stats = sync_wardrobe(session, [dict(RAW[1], sold=False)], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(gone)
    assert stats["removed"] == 1
    assert gone.status == ItemStatus.UNLISTED
    listing = session.scalar(select(Listing).where(Listing.platform_listing_id == "111"))
    assert listing.status == ListingStatus.ENDED
    # the still-present item stays active
    kept = session.scalar(select(Listing).where(Listing.platform_listing_id == "222"))
    assert kept.status == ListingStatus.ACTIVE


def test_empty_scrape_never_reconciles(session):
    # a blocked/failed scrape (no items) must not delist anything
    sync_wardrobe(session, [dict(RAW[0], sold=False)], fetch_bytes=fake_fetch)
    session.commit()
    stats = sync_wardrobe(session, [], fetch_bytes=fake_fetch)
    session.commit()
    assert stats["removed"] == 0
    item = session.scalar(select(Item).where(Item.title == "Levi jeans"))
    assert item.status == ItemStatus.LISTED


def test_import_detected_sale_notifies(session, monkeypatch):
    # import an active item, then re-import it as sold — must ping (not silent)
    sync_wardrobe(session, [dict(RAW[0], sold=False)], fetch_bytes=fake_fetch)
    session.commit()

    pings = []
    import app.sales as sales

    class Spy:
        def send(self, msg): pings.append(msg)
    monkeypatch.setattr(sales, "get_notifier", lambda: Spy())

    stats = sync_wardrobe(session, [dict(RAW[0], sold=True)], fetch_bytes=fake_fetch)
    session.commit()
    assert stats["marked_sold"] == 1
    assert any("SOLD" in m for m in pings)  # went through process_sale -> notifier
    item = session.scalar(select(Item).where(Item.title == "Levi jeans"))
    assert item.status == ItemStatus.SOLD


def test_sync_marks_and_clears_in_review(session):
    # first sync: item 111 is being vetted by Vinted ("Check in progress")
    sync_wardrobe(session, [dict(RAW[0], in_review=True)], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalar(select(Item).where(Item.title == "Levi jeans"))
    assert item.in_review is True

    # re-sync once approved and live: the flag clears
    sync_wardrobe(session, [dict(RAW[0], in_review=False)], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert item.in_review is False


def test_photo_failure_does_not_block_import(session):
    def failing_fetch(url):
        raise RuntimeError("cdn down")

    stats = sync_wardrobe(session, [RAW[0]], fetch_bytes=failing_fetch)
    session.commit()
    assert stats["imported"] == 1
    assert stats["photo_failures"] == 1
    item = session.scalars(select(Item)).first()
    assert item.photos == []


DETAILED = {
    "id": "333", "url": "https://www.vinted.co.uk/items/333",
    "title": "Ralph Lauren Polo, brand: Ralph Lauren, size M",  # alt-text blob
    "price": "", "img": "https://images.vinted.net/c.jpg", "sold": False,
    "details": {
        "title": "Polo Ralph Lauren Polo Shirt Navy M",
        "price": "28.00",
        "brand": "Polo Ralph Lauren",
        "description": "Classic fit, barely worn.",
        "photo_urls": ["https://images.vinted.net/1.jpg",
                       "https://images.vinted.net/2.jpg"],
    },
}


def test_sync_prefers_detail_data(session):
    stats = sync_wardrobe(session, [DETAILED], fetch_bytes=fake_fetch)
    session.commit()
    assert stats["imported"] == 1
    item = session.scalars(select(Item)).first()
    assert item.title == "Polo Ralph Lauren Polo Shirt Navy M"
    assert item.price == Decimal("28.00")
    assert item.brand == "Polo Ralph Lauren"
    assert item.description == "Classic fit, barely worn."
    assert len(item.photos) == 2  # full set, not just the grid cover


def test_reimport_repairs_thin_items(session):
    # first import: pre-details era — blob title, no price, no photos
    thin = {k: v for k, v in DETAILED.items() if k != "details"}

    def failing_fetch(url):
        raise RuntimeError("cdn 403")

    sync_wardrobe(session, [thin], fetch_bytes=failing_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert item.price == Decimal("0.00") and item.photos == []
    assert ", brand:" in item.title

    # re-import with details: everything gets repaired
    stats = sync_wardrobe(session, [DETAILED], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert stats["repaired"] == 1 and stats["imported"] == 0
    assert item.title == "Polo Ralph Lauren Polo Shirt Navy M"
    assert item.price == Decimal("28.00")
    assert item.description == "Classic fit, barely worn."
    assert len(item.photos) == 2

    # a third run changes nothing
    stats = sync_wardrobe(session, [DETAILED], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert stats["repaired"] == 0
    assert len(item.photos) == 2


def test_clean_description_strips_show_more_tail():
    # Prose and spec lines are separate blocks, so one blank row sits between
    # them — the block rule lives in tests/test_description_blocks.py.
    assert (clean_description("Great tee.\nCondition: New… more")
            == "Great tee.\n\nCondition: New")
    # the truncation widget's own "…\nmore" tail goes too
    assert clean_description("Nice top...\nmore") == "Nice top"
    assert clean_description("Line one\n\n\n\nLine two") == "Line one\nLine two"
    # a sentence genuinely ending in 'more' survives
    assert clean_description("Buy this and much more") == "Buy this and much more"


def test_clean_description_drops_empty_fields_and_gaps():
    # an unmeasured bulleted field is dropped; the ones with values stay
    src = ("Measurements:\n\n* Pit to Pit: 19\n* Sleeve:\n* Length: 26.5")
    assert clean_description(src) == "Measurements:\n* Pit to Pit: 19\n* Length: 26.5"
    # a plain empty attribute line goes too
    assert clean_description("Brand: Burberry\nMaterial:\nColour: Pink") == \
        "Brand: Burberry\nColour: Pink"
    # bare section headers (content follows) survive
    assert clean_description("Condition Notes:\n\nNo flaws noted") == (
        "Condition Notes:\nNo flaws noted")
    # no blank rows survive at all
    assert clean_description("Line one\n\n\n\nLine two") == "Line one\nLine two"


def test_parse_description_attributes():
    attrs = parse_description_attributes(
        "Brand: Polo Ralph Lauren\nSize: XL (18–20 / Adult XL)\nColour: White\n"
        "Style: Short Sleeve Crew Neck T-Shirt\nCondition: Brand New With Tags\nExtra line"
    )
    assert attrs["brand"] == "Polo Ralph Lauren"
    assert attrs["size"] == "XL (18–20 / Adult XL)"
    assert attrs["colour"] == "White"
    assert attrs["condition"] == "Brand New With Tags"


def test_condition_from_text():
    assert condition_from_text("Brand New With Tags") == Condition.NEW_WITH_TAGS
    assert condition_from_text("New without tags") == Condition.NEW_WITHOUT_TAGS
    assert condition_from_text("Very good") == Condition.VERY_GOOD
    assert condition_from_text("Good") == Condition.GOOD
    assert condition_from_text("shrug") is None


def test_sync_fills_attributes_from_details(session):
    enriched = dict(DETAILED, details=dict(
        DETAILED["details"],
        description="Brand: Polo Ralph Lauren\nSize: XL\nColour: White\n"
                    "Condition: Brand New With Tags… more",
        attributes={"brand": "Polo Ralph Lauren"},
        category_path="Men > Clothes > T-shirts",
    ))
    sync_wardrobe(session, [enriched], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert item.size == "XL"
    assert item.colour == "White"
    assert item.condition == Condition.NEW_WITH_TAGS
    assert item.category == "Men > Clothes > T-shirts"
    assert not item.description.endswith("more")


def test_dom_attributes_are_authoritative(session):
    # real Vinted attributes (colour "Multi", material "Cotton") override the
    # description's free-text ("Assorted") and populate material
    enriched = dict(DETAILED, details=dict(
        DETAILED["details"],
        description="Colour: Assorted\nMaterial: nonsense",
        attributes={"colour": "Multi", "material": "Cotton", "size": "L",
                    "condition": "New with tags"},
    ))
    sync_wardrobe(session, [enriched], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert item.colour == "Multi"       # DOM wins over description "Assorted"
    assert item.material == "Cotton"
    assert item.size == "L"
    assert item.condition == Condition.NEW_WITH_TAGS


def test_material_falls_back_to_description(session):
    enriched = dict(DETAILED, details=dict(
        DETAILED["details"], description="Material: Wool blend", attributes={}))
    sync_wardrobe(session, [enriched], fetch_bytes=fake_fetch)
    session.commit()
    assert session.scalars(select(Item)).first().material == "Wool blend"


def test_refresh_detects_sold(session):
    # import an active item, then refresh with details reporting it sold
    sync_wardrobe(session, [RAW[0]], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert item.status == ItemStatus.LISTED
    listing = item.listings[0]
    assert listing.status == ListingStatus.ACTIVE

    result = refresh_item_from_details(
        session, item,
        {"sold": True, "status_text": "Sold", "photo_urls": []},
        fetch_bytes=fake_fetch,
    )
    session.commit()
    session.refresh(item)
    assert result["sold"] is True
    assert item.status == ItemStatus.SOLD
    assert item.sold_at is not None
    assert item.listings[0].status == ListingStatus.SOLD


def test_refresh_multiqty_sold_flags_relist_not_soldout(session):
    # multi-quantity item: a detected sale must decrement + flag relist, NOT
    # jump the whole item to SOLD (the bug that stranded the shower gel)
    sync_wardrobe(session, [RAW[0]], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    item.quantity = 3
    session.commit()

    refresh_item_from_details(session, item,
                              {"sold": True, "status_text": "Sold", "photo_urls": []},
                              fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert item.status == ItemStatus.LISTED       # 2 still in stock
    assert item.quantity_sold == 1
    assert item.remaining == 2
    assert item.needs_relist is True              # relist the next unit


def test_refresh_active_item_not_marked_sold(session):
    sync_wardrobe(session, [RAW[0]], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    result = refresh_item_from_details(
        session, item,
        {"sold": False, "status_text": "", "photo_urls": []},
        fetch_bytes=fake_fetch,
    )
    session.commit()
    session.refresh(item)
    assert result["sold"] is False
    assert item.status == ItemStatus.LISTED


def test_mark_vinted_sold_idempotent(session):
    sync_wardrobe(session, [RAW[1]], fetch_bytes=fake_fetch)  # already sold
    session.commit()
    item = session.scalars(select(Item)).first()
    assert item.status == ItemStatus.SOLD
    # marking an already-sold item is a no-op that reports no change
    assert mark_vinted_sold(session, item) is False


def test_block_page_details_are_refused(session):
    # details scraped off Vinted's throttle page must never be written
    poisoned = dict(DETAILED, details={
        "title": "You are rate limited", "price": "",
        "description": "", "photo_urls": [],
    })
    sync_wardrobe(session, [poisoned], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert "rate limited" not in item.title.lower()  # fell back to grid title

    # and an already-poisoned title gets repaired on the next good import
    item.title = "You are rate limited"
    session.commit()
    stats = sync_wardrobe(session, [DETAILED], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert stats["repaired"] == 1
    assert item.title == "Polo Ralph Lauren Polo Shirt Navy M"


def test_needs_details_and_apply(session):
    sync_wardrobe(session, [RAW[0]], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalars(select(Item)).first()
    assert needs_details(item)  # only cover photo, no description

    apply_item_details(session, item, {
        "description": "Great condition, W32 L32",
        "photo_urls": ["https://images.vinted.net/1.jpg",
                       "https://images.vinted.net/2.jpg",
                       "https://images.vinted.net/3.jpg"],
    }, fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)

    assert item.description == "Great condition, W32 L32"
    assert len(item.photos) == 3  # thumbnail replaced by full set
    assert not needs_details(item)

    # applying again must not duplicate photos or overwrite the description
    apply_item_details(session, item, {
        "description": "different", "photo_urls": ["https://images.vinted.net/9.jpg"],
    }, fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert item.description == "Great condition, W32 L32"
    assert len(item.photos) == 3


def test_auto_relist_pending_gated_by_config(session, monkeypatch):
    from app.routes import vinted as vroute
    # config flag off -> no-op regardless of pending items
    monkeypatch.setattr(vroute, "load_yaml", lambda: {"vinted": {"auto_relist": False}}, raising=False)
    # (auto_relist_pending imports load_yaml locally, so patch the source)
    import app.config as cfg
    monkeypatch.setattr(cfg, "load_yaml", lambda: {"vinted": {"auto_relist": False}})
    assert vroute.auto_relist_pending() == 0


def test_sync_detects_sold_from_item_details(session):
    # grid says active, but the item page (details) says sold -> must mark sold
    sync_wardrobe(session, [dict(RAW[0], sold=False)], fetch_bytes=fake_fetch)
    session.commit()
    updated = [dict(RAW[0], sold=False, details={"sold": True})]
    stats = sync_wardrobe(session, updated, fetch_bytes=fake_fetch)
    session.commit()
    assert stats["marked_sold"] == 1
    item = session.scalar(select(Item).where(Item.title == "Levi jeans"))
    assert item.status == ItemStatus.SOLD


def test_reimport_keeps_replaced_photos(session):
    # thin import (1 grid photo), then the user replaces with their own + flags it
    thin = {k: v for k, v in DETAILED.items() if k != "details"}
    sync_wardrobe(session, [thin], fetch_bytes=fake_fetch)
    session.commit()
    item = session.scalar(select(Item).where(Item.title.like("%Ralph Lauren%")))
    item.photos_replaced = True
    session.commit()
    photos_before = [p.filename for p in item.photos]

    # re-import with the full detail photo set — must NOT overwrite own photos
    sync_wardrobe(session, [DETAILED], fetch_bytes=fake_fetch)
    session.commit()
    session.refresh(item)
    assert [p.filename for p in item.photos] == photos_before


def test_published_vinted_draft_links_not_duplicates(session):
    # an item drafted to Vinted: has a DRAFT marker, no live listing
    item = Item(sku="CL-DRAFT1", title="Levi jeans", status=ItemStatus.DRAFT)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="", status=ListingStatus.DRAFT))
    session.commit()

    # the wardrobe import now sees a NEW listing with the same title (published)
    stats = sync_wardrobe(session, [dict(RAW[0], sold=False)], fetch_bytes=fake_fetch)
    session.commit()

    items = session.scalars(select(Item)).all()
    assert len(items) == 1                       # linked, not duplicated
    assert stats["imported"] == 0
    listing = session.scalar(select(Listing).where(Listing.platform_listing_id == "111"))
    assert listing.item_id == item.id
    assert listing.status == ListingStatus.ACTIVE
    session.refresh(item)
    assert item.status == ItemStatus.LISTED


def test_manual_relist_links_to_restocked_item(session):
    # multi-qty item: old Vinted listing sold, stock remains, seller relists
    # BY HAND on Vinted — the import must attach the new listing, not duplicate
    item = Item(sku="CL-RELIST1", title="Levi jeans", status=ItemStatus.LISTED,
                quantity=3, quantity_sold=1, needs_relist=True)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="OLD1", status=ListingStatus.SOLD))
    session.commit()

    stats = sync_wardrobe(session, [dict(RAW[0], sold=False)], fetch_bytes=fake_fetch)
    session.commit()

    assert stats["imported"] == 0                # linked, not duplicated
    assert len(session.scalars(select(Item)).all()) == 1
    new = session.scalar(select(Listing).where(Listing.platform_listing_id == "111"))
    assert new.item_id == item.id
    assert new.status == ListingStatus.ACTIVE
    session.refresh(item)
    assert item.needs_relist is False            # relist satisfied


def test_draft_match_links_exact_twin(session):
    # two drafted items identical except the size: the exact-title match must
    # link (the near-tie guard used to reject it and duplicate the item)
    from app.vinted_import import _match_vinted_draft
    for size in ("Small", "Medium"):
        it = Item(sku=f"CL-TW{size[0]}", title=f"Calvin Klein Logo T-Shirt Black {size}",
                  status=ItemStatus.DRAFT)
        session.add(it)
        session.flush()
        session.add(Listing(item_id=it.id, platform=Platform.VINTED,
                            platform_listing_id="", status=ListingStatus.DRAFT))
    session.commit()
    got = _match_vinted_draft(session, "Calvin Klein Logo T-Shirt Black Medium")
    assert got is not None
    assert got[0].title.endswith("Medium")
    # a title matching both twins equally must stay unlinked (genuinely ambiguous)
    assert _match_vinted_draft(session, "Calvin Klein Logo T-Shirt Black") is None
    # an alt-text blob title (grid scrape without a detail-fetch) still links
    got = _match_vinted_draft(
        session, "Calvin Klein Logo T-Shirt Black Small, brand: Calvin Klein, "
                 "condition: New with tags, size: S")
    assert got is not None
    assert got[0].title.endswith("Small")


def test_draft_match_identical_titles_link_one_each(session):
    # two drafts with IDENTICAL titles (e.g. two of the same trading card):
    # each published listing should link to one of them, not duplicate
    from app.vinted_import import _match_vinted_draft
    for sku in ("CL-GAB1", "CL-GAB2"):
        it = Item(sku=sku, title="Gabite SV39 Hidden Fates Shiny Vault Card",
                  status=ItemStatus.DRAFT)
        session.add(it)
        session.flush()
        session.add(Listing(item_id=it.id, platform=Platform.VINTED,
                            platform_listing_id="", status=ListingStatus.DRAFT))
    session.commit()

    first = _match_vinted_draft(session, "Gabite SV39 Hidden Fates Shiny Vault Card")
    assert first is not None
    # consume it (as the import would) so the second listing links the other
    first[1].platform_listing_id = "L1"
    first[1].status = ListingStatus.ACTIVE
    session.commit()
    second = _match_vinted_draft(session, "Gabite SV39 Hidden Fates Shiny Vault Card")
    assert second is not None
    assert second[0].id != first[0].id            # the other draft, not a repeat


def test_draft_match_near_twins_with_extra_words(session):
    # real regression: near-twins where the published title carries extra
    # descriptive words ("... White Size L Mens Tee") so even the right match
    # scores well below 1.0, while a colour/size twin sits within the old flat
    # margin — the dominance tie-break must still pick the distinguishing one.
    from app.vinted_import import _match_vinted_draft
    variants = ["Organic Cotton Classic-Fit T-Shirt White Size L Mens Tee",
                "Organic Cotton Classic-Fit T-Shirt Light Blue Size L Mens Tee",
                "Organic Cotton Classic-Fit T-Shirt Light Blue Size S Mens Tee"]
    for i, title in enumerate(variants):
        it = Item(sku=f"CL-TW{i}", title=f"Lululemon {title}", status=ItemStatus.DRAFT)
        session.add(it)
        session.flush()
        session.add(Listing(item_id=it.id, platform=Platform.VINTED,
                            platform_listing_id="", status=ListingStatus.DRAFT))
    session.commit()

    got = _match_vinted_draft(session, "Lululemon Organic Cotton Classic-Fit "
                              "T-Shirt White Size L Medium")
    assert got is not None and "White" in got[0].title
    got = _match_vinted_draft(session, "Lululemon Organic Cotton Classic-Fit "
                              "T-Shirt Light Blue Size S")
    assert got is not None and got[0].title.endswith("Size S Mens Tee")


def test_a_sale_takes_one_unit_even_when_live_on_two_accounts(session):
    """The same item up on two Vinted accounts is still one sale when one of
    them sells — the old loop charged a unit per listing and marked the other
    account's live listing sold along with it."""
    from app.models import Item, ItemStatus, Listing, ListingStatus, Platform
    from app.vinted_import import mark_vinted_sold

    item = Item(sku="CL-TWO", title="On two accounts", quantity=2,
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    for lid in ("A1", "B1"):
        session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                            platform_listing_id=lid, status=ListingStatus.ACTIVE))
    session.flush()

    assert mark_vinted_sold(session, item) is True
    assert item.quantity_sold == 1
    assert item.remaining == 1
    sold = [l for l in item.listings if l.status == ListingStatus.SOLD]
    still_live = [l for l in item.listings if l.status == ListingStatus.ACTIVE]
    assert len(sold) == 1 and len(still_live) == 1
    assert item.status == ItemStatus.LISTED, "stock remains, so not sold out"
