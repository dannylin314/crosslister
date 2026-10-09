"""Marking down listings that have stopped being seen.

30 of 55 live Vinted listings had never had a price cut, the oldest sitting 25
days at full price. A drop notifies everyone who favourited the item, which is
the free half of getting seen again — so it is worth doing, and worth doing at
an hour a person would plausibly be doing it.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.jobs import _in_price_drop_window
from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform, VintedAccount)


# ---- normal hours ----

def at(hour):
    return datetime(2026, 9, 18, hour, 0)


def test_the_middle_of_the_night_is_not_normal_hours(monkeypatch):
    monkeypatch.setattr("app.jobs.load_yaml_live",
                        lambda: {"vinted": {"price_drop_window_start": 9,
                                            "price_drop_window_end": 21}})
    assert not _in_price_drop_window(at(3))
    assert not _in_price_drop_window(at(6))


def test_the_working_day_is(monkeypatch):
    monkeypatch.setattr("app.jobs.load_yaml_live",
                        lambda: {"vinted": {"price_drop_window_start": 9,
                                            "price_drop_window_end": 21}})
    for hour in (9, 12, 17, 20):
        assert _in_price_drop_window(at(hour)), hour
    assert not _in_price_drop_window(at(21)), "21 is when it stops"


def test_the_window_can_be_switched_off(monkeypatch):
    monkeypatch.setattr("app.jobs.load_yaml_live",
                        lambda: {"vinted": {"price_drop_window_start": 0,
                                            "price_drop_window_end": 0}})
    assert _in_price_drop_window(at(3))


def test_a_markdown_queued_at_night_waits(monkeypatch, session):
    """It stays queued rather than being dropped — the press is remembered."""
    from app import jobs
    from app.models import Job

    monkeypatch.setattr("app.jobs.load_yaml_live",
                        lambda: {"vinted": {"price_drop_window_start": 9,
                                            "price_drop_window_end": 21}})
    monkeypatch.setattr(jobs, "_in_price_drop_window", lambda *a: False)
    account = VintedAccount(label="seller-one", profile_dir="p1", enabled=True)
    session.add(account)
    item = Item(sku="CL-NIGHT", title="Thing", price=Decimal("30"), quantity=1,
                condition=Condition.VERY_GOOD, status=ItemStatus.LISTED)
    session.add_all([account, item])
    session.flush()
    session.add(Job(item_id=item.id, action="vinted-price", status="queued",
                    account_id=account.id, payload="10"))
    session.commit()
    assert jobs._next_queued() is None, "a markdown ran at night"

    monkeypatch.setattr(jobs, "_in_price_drop_window", lambda *a: True)
    assert jobs._next_queued() is not None, "it never ran once the hour came"


# ---- choosing what is stale ----

@pytest.fixture()
def wardrobe(session):
    account = VintedAccount(label="seller-one", profile_dir="p1", enabled=True)
    session.add(account)
    session.flush()
    now = datetime.now(timezone.utc)

    def add(sku, age_days, price="30", dropped_days_ago=None, status=ListingStatus.ACTIVE):
        item = Item(sku=sku, title=f"Thing {sku}", price=Decimal(price), quantity=1,
                    condition=Condition.VERY_GOOD, status=ItemStatus.LISTED,
                    price_dropped_at=(now - timedelta(days=dropped_days_ago)
                                      if dropped_days_ago is not None else None))
        session.add(item)
        session.flush()
        session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                            platform_listing_id=f"L{sku}", account_id=account.id,
                            status=status, created_at=now - timedelta(days=age_days)))
        return item

    add("CL-OLD", 25)                      # stale, never cut
    add("CL-EDGE", 14)                     # exactly the threshold
    add("CL-FRESH", 3)                     # too new
    add("CL-JUSTCUT", 30, dropped_days_ago=2)   # cut two days ago
    add("CL-CUTLONG", 30, dropped_days_ago=40)  # cut ages ago, fair game
    add("CL-ENDED", 40, status=ListingStatus.ENDED)
    add("CL-PENNY", 30, price="1.00")      # too low to cut
    session.commit()
    return account


def picked(session, percent=Decimal("10"), days=14):
    from app.routes.vinted import _stale_vinted_listings
    return {r["item"].sku for r in _stale_vinted_listings(session, days, percent)}


def test_an_old_uncut_listing_is_picked(session, wardrobe):
    assert "CL-OLD" in picked(session)


def test_the_threshold_is_inclusive(session, wardrobe):
    assert "CL-EDGE" in picked(session)


def test_a_fresh_listing_is_left_alone(session, wardrobe):
    assert "CL-FRESH" not in picked(session)


def test_something_just_cut_is_left_to_breathe(session, wardrobe):
    """Repeated markdowns on one item read as a fire sale."""
    assert "CL-JUSTCUT" not in picked(session)


def test_something_cut_long_ago_is_fair_game(session, wardrobe):
    assert "CL-CUTLONG" in picked(session)


def test_an_ended_listing_is_not_touched(session, wardrobe):
    assert "CL-ENDED" not in picked(session)


def test_a_price_too_low_to_cut_is_skipped(session, wardrobe):
    """Vinted will not take a listing under £1, so a cut that lands there is
    no cut at all."""
    assert "CL-PENNY" not in picked(session)


def test_the_age_can_be_widened(session, wardrobe):
    assert "CL-FRESH" not in picked(session, days=7)
    assert "CL-FRESH" in picked(session, days=1)


# ---- the page ----

def test_the_preview_lists_them_with_both_prices(client, session, wardrobe):
    html = client.get("/vinted/price-drop/stale?percent=10&days=14").text
    assert "CL-OLD" in html
    assert "CL-FRESH" not in html
    assert "£30.00" in html and "£27.00" in html, "the after price is not shown"


def test_the_preview_changes_nothing(client, session, wardrobe):
    """Looking must not mark anything down."""
    before = [(i.sku, i.price_vinted, i.price_dropped_at)
              for i in session.scalars(select(Item)).all()]
    client.get("/vinted/price-drop/stale")
    session.rollback()
    session.expire_all()
    after = [(i.sku, i.price_vinted, i.price_dropped_at)
             for i in session.scalars(select(Item)).all()]
    assert before == after


def test_the_button_posts_the_whole_list_to_the_existing_endpoint(client, session,
                                                                  wardrobe):
    html = client.get("/vinted/price-drop/stale").text
    assert 'action="/vinted/price-drop"' in html
    assert 'name="item_ids"' in html
    assert 'name="percent"' in html


def test_it_says_when_the_work_will_happen(client, session, wardrobe):
    html = client.get("/vinted/price-drop/stale").text
    assert "9am" in html or "any time" in html
