"""Bulk price drops, and pushing inventory edits to a live Vinted listing."""
from decimal import Decimal

import pytest

from app.pricing import MIN_PRICE, PriceDropError, drop_price, parse_percent


# ---------- the arithmetic ----------

@pytest.mark.parametrize("current,percent,expected", [
    ("25.00", 10, "22"),        # 22.50 -> a whole pound, rounded down
    ("25.00", 5, "23"),
    ("18.00", 10, "16"),
    ("50.00", 15, "42"),
    ("9.99", 5, "9"),
])
def test_a_drop_lands_on_a_whole_pound(current, percent, expected):
    """Round prices are what a person picks. Pennies on a marked-down item
    read as a machine working out a percentage."""
    assert drop_price(Decimal(current), Decimal(percent)) == Decimal(expected)


@pytest.mark.parametrize("current,percent", [
    ("25.00", 10), ("35.00", 10), ("45.00", 15), ("18.00", 5), ("120.00", 10),
])
def test_a_drop_is_never_smaller_than_asked(current, percent):
    """Rounding to the NEAREST pound would sometimes cut less than the
    percentage says. Rounding down never does."""
    was, pct = Decimal(current), Decimal(percent)
    now = drop_price(was, pct)
    assert now <= was * (Decimal(100) - pct) / Decimal(100)


def test_no_price_ever_carries_pennies():
    for current in ("35.00", "44.99", "12.50", "7.35", "99.01"):
        now = drop_price(Decimal(current), Decimal(10))
        if now is not None:
            assert now == now.to_integral_value(), f"{current} -> {now}"


def test_the_floor_is_respected():
    assert drop_price(Decimal("1.05"), Decimal(10)) is None      # would be £0.94
    # £1.20 at -10% is £1.08, which is £1 once rounded to a whole pound — the
    # floor exactly, so it stands.
    assert drop_price(Decimal("1.20"), Decimal(10)) == Decimal("1")
    assert MIN_PRICE == Decimal("1.00")


@pytest.mark.parametrize("current", [None, Decimal("0"), Decimal("-5")])
def test_there_is_nothing_to_cut(current):
    assert drop_price(current, Decimal(10)) is None


def test_a_drop_that_rounds_back_to_the_same_price_is_refused():
    """1% off £1.20 is £1.188 -> £1.18; but 1% off £1.00 can't go lower."""
    assert drop_price(Decimal("1.00"), Decimal(1)) is None


@pytest.mark.parametrize("raw,expected", [("5", 5), ("10", 10), (" 15 ", 15),
                                          ("7.5", Decimal("7.5")), ("20%", 20)])
def test_percentages_people_actually_type(raw, expected):
    assert parse_percent(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "0", "-5", "abc", "95", None])
def test_a_nonsense_percentage_is_refused_not_guessed(raw):
    with pytest.raises(PriceDropError):
        parse_percent(raw)


# ---------- the route ----------

FORM = {"title": "Nike Hoodie Grey", "description": "", "brand": "Nike",
        "category": "hoodies", "size": "M", "colour": "Grey", "condition": "good",
        "price": "25.00", "quantity": "1"}


def make_live_item(client, session, price="25.00", listing_id="V1"):
    from app.models import Item, Listing, ListingStatus, Photo, Platform
    resp = client.post("/items", data={**FORM, "price": price},
                       follow_redirects=False)
    item_id = int(resp.headers["location"].rsplit("/", 1)[1])
    session.add(Photo(item_id=item_id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item_id, platform=Platform.VINTED, account_id=1,
                        platform_listing_id=listing_id, status=ListingStatus.ACTIVE))
    session.commit()
    return item_id


def test_a_live_listing_is_queued_to_be_discounted_from_its_own_price(client,
                                                                      session):
    """The discount comes off what the listing is LIVE at, which only the edit
    form knows — so the route queues the percentage rather than guessing from
    the stored price."""
    from app.models import Item, Job

    item_id = make_live_item(client, session)
    resp = client.post("/vinted/price-drop",
                       data={"item_ids": [item_id], "percent": "10", "next": "/"},
                       follow_redirects=False)

    assert resp.status_code == 303
    job = session.query(Job).filter(Job.action == "vinted-price").one()
    assert job.item_id == item_id
    assert job.payload == "10", "the job carries the percentage"
    assert session.query(Job).filter(Job.action == "vinted-update").count() == 0

    item = session.get(Item, item_id)
    session.refresh(item)
    assert item.price_vinted is None, "not guessed up front — the job sets it"
    assert item.price == Decimal("25.00"), "the eBay price must not move"


def test_an_item_with_no_live_listing_is_stored_but_not_queued(client, session):
    from app.models import Item, Job, Listing, ListingStatus

    item_id = make_live_item(client, session)
    listing = session.query(Listing).filter(Listing.item_id == item_id).one()
    listing.status = ListingStatus.ENDED
    session.commit()

    client.post("/vinted/price-drop",
                data={"item_ids": [item_id], "percent": "10", "next": "/"})

    session.expire_all()
    assert session.get(Item, item_id).price_vinted == Decimal("22")
    assert session.query(Job).count() == 0, "nothing live to push it to"


def test_a_bad_percentage_changes_nothing(client, session):
    from app.models import Item

    item_id = make_live_item(client, session)
    resp = client.post("/vinted/price-drop",
                       data={"item_ids": [item_id], "percent": "nope", "next": "/"},
                       follow_redirects=False)

    assert "error=" in resp.headers["location"]
    session.expire_all()
    assert session.get(Item, item_id).price_vinted is None


def test_an_offline_item_too_cheap_to_cut_is_skipped_not_broken(client, session):
    from app.models import Item, Job, Listing, ListingStatus
    from urllib.parse import unquote

    item_id = make_live_item(client, session, price="1.05")
    session.query(Listing).filter(Listing.item_id == item_id).one().status = \
        ListingStatus.ENDED
    session.commit()

    resp = client.post("/vinted/price-drop",
                       data={"item_ids": [item_id], "percent": "10", "next": "/"},
                       follow_redirects=False)

    assert "skipped" in unquote(resp.headers["location"])
    session.expire_all()
    assert session.get(Item, item_id).price_vinted is None
    assert session.query(Job).count() == 0


def test_an_offline_item_falls_back_to_its_stored_price(client, session):
    """Nothing live to read, so the stored price is the only thing to discount."""
    from app.models import Item, Job, Listing, ListingStatus
    from urllib.parse import unquote

    item_id = make_live_item(client, session, price="100.00")
    session.query(Listing).filter(Listing.item_id == item_id).one().status = \
        ListingStatus.ENDED
    session.commit()

    resp = client.post("/vinted/price-drop",
                       data={"item_ids": [item_id], "percent": "10"},
                       follow_redirects=False)

    session.expire_all()
    assert session.get(Item, item_id).price_vinted == Decimal("90.00")
    assert "not live" in unquote(resp.headers["location"])
    assert session.query(Job).count() == 0


# ---------- pushing an edit to the live listing ----------

def test_the_update_job_sends_the_stored_title_description_and_price(session,
                                                                     client,
                                                                     monkeypatch):
    from app.models import Item
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V7")
    item = session.get(Item, item_id)
    item.title = "Nike Tech Fleece Hoodie Grey Medium"
    item.description = "Barely worn, no marks."
    item.price_vinted = Decimal("19.00")
    session.commit()

    sent = {}

    class Adapter:
        def update_listing(self, ref, price=None, title=None,
                           description=None, percent_off=None):
            sent.update(listing=ref.listing_id, price=price, title=title,
                        description=description)
            return {}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_update_core(item_id)

    assert "✓" in result
    assert sent["listing"] == "V7"
    assert sent["price"] == Decimal("19.00")
    assert sent["title"] == "Nike Tech Fleece Hoodie Grey Medium"
    assert sent["description"] == "Barely worn, no marks."


def test_an_unconfirmed_edit_is_reported_not_swallowed(session, client, monkeypatch):
    from app.routes import vinted as vr
    from app.platforms.vinted.adapter import VintedActionIncomplete

    item_id = make_live_item(client, session, listing_id="V8")

    class Adapter:
        def update_listing(self, ref, **kw):
            raise VintedActionIncomplete("price is 25.00, not 22.50")

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_update_core(item_id)

    assert "not confirmed" in result
    assert "22.50" in result


def test_nothing_live_means_nothing_to_update(session, client, monkeypatch):
    from app.models import Listing, ListingStatus
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V9")
    listing = session.query(Listing).filter(Listing.item_id == item_id).one()
    listing.status = ListingStatus.ENDED
    session.commit()

    def must_not_run(account=None):
        raise AssertionError("must not open a browser with nothing to edit")

    monkeypatch.setattr(vr, "_adapter", must_not_run)
    assert "no live Vinted listing" in vr._vinted_update_core(item_id)


# ---------- the bulk endpoint gates each action on the right state ----------

def test_bulk_update_targets_items_that_ARE_live(client, session):
    """Updating acts on a live listing; the gate was written for actions that
    create one, so it skipped exactly the items it should have queued."""
    from app.models import Job
    from urllib.parse import unquote

    live_item = make_live_item(client, session, listing_id="V20")
    resp = client.post("/queue/add-bulk",
                       data={"action": "vinted-update", "item_ids": [live_item],
                             "next": "/vinted/items"}, follow_redirects=False)

    assert "for 1 item" in unquote(resp.headers["location"]),         unquote(resp.headers["location"])
    assert session.query(Job).filter(Job.action == "vinted-update").count() == 1


def test_bulk_update_skips_an_item_with_nothing_live(client, session):
    from app.models import Job, Listing, ListingStatus

    item_id = make_live_item(client, session, listing_id="V21")
    session.query(Listing).filter(Listing.item_id == item_id).one().status =         ListingStatus.ENDED
    session.commit()

    client.post("/queue/add-bulk", data={"action": "vinted-update",
                                         "item_ids": [item_id]})
    assert session.query(Job).filter(Job.action == "vinted-update").count() == 0


def test_a_zero_price_is_never_pushed_to_a_live_listing(client, session):
    from app.models import Item, Job
    from urllib.parse import unquote

    item_id = make_live_item(client, session, listing_id="V22")
    item = session.get(Item, item_id)
    item.price = 0
    session.commit()

    resp = client.post("/queue/add-bulk",
                       data={"action": "vinted-update", "item_ids": [item_id]},
                       follow_redirects=False)

    assert "no price" in unquote(resp.headers["location"])
    assert session.query(Job).filter(Job.action == "vinted-update").count() == 0


def test_a_price_drop_posted_to_the_job_endpoint_is_refused_clearly(client, session):
    from urllib.parse import unquote

    item_id = make_live_item(client, session, listing_id="V23")
    resp = client.post("/queue/add-bulk",
                       data={"action": "price-drop-10", "item_ids": [item_id]},
                       follow_redirects=False)
    assert "price-drop" in unquote(resp.headers["location"])


# ---------- a price drop touches the price and nothing else ----------

def test_a_price_job_sends_only_the_price(session, client, monkeypatch):
    from app.models import Item
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V30")
    item = session.get(Item, item_id)
    item.title = "A title Vinted may have edited"
    item.description = "A description worth not clobbering"
    item.price_vinted = Decimal("19.00")
    session.commit()

    sent = {}

    class Adapter:
        def update_listing(self, ref, price=None, title=None,
                           description=None, percent_off=None):
            sent.update(price=price, title=title, description=description)
            return {}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_update_core(item_id, price_only=True)

    assert sent["price"] == Decimal("19.00")
    assert sent["title"] is None, "a price drop must not touch the title"
    assert sent["description"] is None, "…nor retype the description"
    assert "price set to" in result


def test_a_full_update_still_sends_everything(session, client, monkeypatch):
    from app.models import Item
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V31")
    item = session.get(Item, item_id)
    item.description = "Barely worn"
    session.commit()

    sent = {}

    class Adapter:
        def update_listing(self, ref, price=None, title=None,
                           description=None, percent_off=None):
            sent.update(price=price, title=title, description=description)
            return {}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    vr._vinted_update_core(item_id)

    assert sent["title"] and sent["description"] == "Barely worn"


# ---------- and nothing is retyped when it already matches ----------

def test_fields_that_already_match_are_not_retyped():
    """Typing is human-paced (~40-120ms a character): retyping an unchanged
    description is a minute of browser time and overwrites whatever is on
    Vinted."""
    from app.platforms.vinted.adapter import changed_fields

    current = {"title": "Nike Hoodie Grey", "description": "Barely worn",
               "price": "25.00"}
    wanted = {"title": "Nike Hoodie Grey", "description": "Barely worn",
              "price": Decimal("22.50")}
    assert changed_fields(current, wanted) == {"price": Decimal("22.50")}


def test_whitespace_differences_do_not_count_as_a_change():
    from app.platforms.vinted.adapter import changed_fields

    current = {"description": "Barely worn." + chr(13) + chr(10) * 2 + "No marks."}
    wanted = {"description": "Barely worn." + chr(10) * 2 + "No marks."}
    assert changed_fields(current, wanted) == {}


def test_a_field_that_cannot_be_read_is_treated_as_different():
    """Better a slow retype than a silent no-op."""
    from app.platforms.vinted.adapter import changed_fields

    assert changed_fields({"title": None}, {"title": "Nike Hoodie"}) == {
        "title": "Nike Hoodie"}


def test_an_already_correct_price_is_left_alone():
    from app.platforms.vinted.adapter import changed_fields

    assert changed_fields({"price": "22.50"}, {"price": Decimal("22.50")}) == {}
    assert changed_fields({"price": "25.00"}, {"price": Decimal("22.50")}) == {
        "price": Decimal("22.50")}


def test_the_job_reports_when_there_was_nothing_to_do(session, client, monkeypatch):
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V32")

    class Adapter:
        def update_listing(self, ref, **kw):
            return {"unchanged": True}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    assert "already" in vr._vinted_update_core(item_id, price_only=True)


# ---------- the discount is off the LIVE price, not the stored one ----------

def test_the_job_discounts_the_price_the_listing_is_actually_at(session, client,
                                                                monkeypatch):
    """Inventory says £25 but the listing is live at £30 (changed on Vinted
    directly). 10% off has to be £27, not £22.50."""
    from app.models import Item
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, price="25.00", listing_id="V40")
    seen = {}

    class Adapter:
        def update_listing(self, ref, price=None, title=None, description=None,
                           percent_off=None):
            seen.update(price=price, percent_off=percent_off, title=title)
            return {"applied_price": Decimal("27.00"), "from": Decimal("30.00")}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_update_core(item_id, price_only=True, percent_off="10")

    assert seen["percent_off"] == "10"
    assert seen["price"] is None, "no price sent — the form's own price is the base"
    assert seen["title"] is None
    assert "30.00" in result and "27.00" in result

    session.expire_all()
    item = session.get(Item, item_id)
    assert item.price_vinted == Decimal("27.00"), "inventory follows the listing"
    assert item.price_dropped_at is not None


def test_a_live_price_too_low_to_discount_is_left_alone(session, client,
                                                        monkeypatch):
    from app.models import Item
    from app.routes import vinted as vr

    item_id = make_live_item(client, session, listing_id="V41")

    class Adapter:
        def update_listing(self, ref, **kw):
            return {"unchanged": True, "from": Decimal("1.05"),
                    "reason": "too low to discount"}

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_update_core(item_id, price_only=True, percent_off="10")

    assert "too low" in result
    session.expire_all()
    assert session.get(Item, item_id).price_vinted is None


def test_the_discount_arithmetic_runs_on_whatever_the_form_holds():
    """Whatever the live price is — pennies and all — the result is a whole
    pound, because that is what goes back onto the listing."""
    assert drop_price(Decimal("30.00"), Decimal("10")) == Decimal("27")
    assert drop_price(Decimal("22.50"), Decimal("10")) == Decimal("20")
