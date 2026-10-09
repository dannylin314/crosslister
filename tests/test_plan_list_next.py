"""Turning the plan into listings, a few at a time.

Nothing goes out that wasn't pressed for. Two rations apply, because volume
and timing are what a "commercial selling" restriction reads — at most N per
account per day, and only inside the evening window. Pressing outside the
window doesn't refuse and doesn't publish at 2am: the entries wait, and start
by themselves when the window opens.
"""
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.auto_list import allowance, in_window, window_label
from app.models import (Condition, Item, ItemStatus, Job, Listing,
                        ListingStatus, Photo, Platform, QueueEntry,
                        VintedAccount)

EVENING = datetime(2026, 9, 11, 19, 30)     # inside 18-23
AFTERNOON = datetime(2026, 9, 11, 14, 0)    # outside it


# ---- the arithmetic, on its own ----

def test_the_window_is_half_open():
    assert in_window(datetime(2026, 9, 11, 18), 18, 23)
    assert in_window(datetime(2026, 9, 11, 22, 59), 18, 23)
    assert not in_window(datetime(2026, 9, 11, 23), 18, 23), "23 is when it stops"
    assert not in_window(datetime(2026, 9, 11, 17, 59), 18, 23)


def test_a_window_that_wraps_midnight_goes_the_long_way():
    assert in_window(datetime(2026, 9, 11, 23), 22, 2)
    assert in_window(datetime(2026, 9, 11, 1), 22, 2)
    assert not in_window(datetime(2026, 9, 11, 12), 22, 2)


def test_an_empty_window_means_any_time():
    assert in_window(datetime(2026, 9, 11, 4), 0, 0)
    assert window_label(0, 0) == "any time"


def test_the_window_reads_as_a_clock():
    assert window_label(18, 23) == "6pm–11pm"


def test_the_allowance_never_goes_negative():
    assert allowance(3, 0) == 3
    assert allowance(3, 2) == 1
    assert allowance(3, 5) == 0, "over the cap is not a credit"
    assert allowance(0, 99) > 0, "0 means no cap"


# ---- the route ----

@pytest.fixture()
def plan(client, session):
    """One enabled account with three items queued in the plan."""
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    account = VintedAccount(label="seller-one", profile_dir="p1", enabled=True)
    session.add(account)
    session.flush()
    for position, sku in enumerate(("CL-A", "CL-B", "CL-C")):
        item = Item(sku=sku, title=f"Thing {sku}", brand="Carhartt",
                    price=Decimal("20"), quantity=1, ready_to_list=True,
                    condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED)
        session.add(item)
        session.flush()
        session.add(Photo(item_id=item.id, filename=f"{sku}.jpg",
                          original_filename=f"{sku}.jpg", position=0))
        session.add(QueueEntry(item_id=item.id, account_id=account.id,
                               position=position, status="queued"))
    session.commit()
    return account


def press(client, count=3, now=""):
    """now="1" is the second button: go whatever the hour."""
    data = {"count": count}
    if now:
        data["now"] = now
    return client.post("/plan/list-next", data=data, follow_redirects=False)


def at(monkeypatch, when, limit=3, start=18, end=23):
    """Put the clock at a given time of day, with a given ration."""
    monkeypatch.setattr("app.routes.plan._pacing",
                        lambda: {"limit": limit, "start": start, "end": end})
    monkeypatch.setattr("app.routes.plan.datetime",
                        type("D", (), {"now": staticmethod(lambda: when)}))


def jobs_of(session):
    session.rollback()
    return session.scalars(select(Job).where(Job.action == "vinted-list")).all()


def entries_with(session, status):
    session.rollback()
    return session.scalars(select(QueueEntry)
                           .where(QueueEntry.status == status)).all()


def test_pressing_it_inside_the_window_starts_straight_away(client, session, plan,
                                                            monkeypatch):
    at(monkeypatch, EVENING)
    press(client, count=2)
    assert len(jobs_of(session)) == 2
    assert entries_with(session, "waiting") == []


def test_outside_the_window_nothing_starts_yet(client, session, plan, monkeypatch):
    """The press is remembered, not refused — and nothing opens the browser."""
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    assert jobs_of(session) == []
    waiting = entries_with(session, "waiting")
    assert len(waiting) == 2
    assert "6pm" in waiting[0].note


def test_the_window_opening_starts_what_was_waiting(client, session, plan,
                                                    monkeypatch):
    """The whole point: press at 2pm, and at 6pm it goes by itself."""
    from app.routes.plan import release_waiting
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    assert jobs_of(session) == []

    at(monkeypatch, EVENING)
    assert release_waiting() == 2
    assert len(jobs_of(session)) == 2
    assert entries_with(session, "waiting") == []


def test_the_release_does_nothing_before_the_window(client, session, plan,
                                                    monkeypatch):
    from app.routes.plan import release_waiting
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    assert release_waiting() == 0, "still the afternoon"
    assert jobs_of(session) == []


def test_the_release_honours_the_daily_cap(client, session, plan, monkeypatch):
    """Waiting work is not a way round the cap — the cap is applied when the
    work actually starts, which is hours after the press."""
    from app.routes.plan import release_waiting
    at(monkeypatch, AFTERNOON, limit=3)
    press(client, count=3)
    at(monkeypatch, EVENING, limit=1)
    assert release_waiting() == 1
    assert len(jobs_of(session)) == 1


def test_the_release_skips_a_paused_account(client, session, plan, monkeypatch):
    from app.routes.plan import release_waiting
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    plan.enabled = False
    session.commit()
    at(monkeypatch, EVENING)
    assert release_waiting() == 0
    assert jobs_of(session) == []


def test_waiting_entries_can_be_put_back(client, session, plan, monkeypatch):
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    client.post("/plan/unwait", follow_redirects=False)
    assert entries_with(session, "waiting") == []
    assert len(entries_with(session, "queued")) == 3


def test_an_entry_handed_over_leaves_the_plan(client, session, plan, monkeypatch):
    """Otherwise a second press queues the same item again."""
    at(monkeypatch, EVENING)
    press(client, count=2)
    assert len(entries_with(session, "queued")) == 1
    handed = entries_with(session, "listing")
    assert len(handed) == 2
    assert all(e.listed_at is not None for e in handed)


def test_the_daily_cap_is_the_ceiling(client, session, plan, monkeypatch):
    at(monkeypatch, EVENING, limit=2)
    press(client, count=3)
    assert len(jobs_of(session)) == 2, "asked for 3, allowed 2"


def test_listings_already_made_today_count_against_the_cap(client, session, plan,
                                                           monkeypatch):
    """The cap is per day, not per press — a listing made any other way (the
    inventory's bulk queue, or by hand) has spent the allowance too."""
    at(monkeypatch, EVENING, limit=3)
    item = session.scalars(select(Item)).first()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="99", account_id=plan.id,
                        status=ListingStatus.ACTIVE))
    session.commit()
    press(client, count=3)
    assert len(jobs_of(session)) == 2, "one of today's three is already spent"


def test_a_second_press_cannot_double_spend_the_allowance(client, session, plan,
                                                          monkeypatch):
    """Queued jobs count too: two presses a minute apart must not each see an
    empty day."""
    at(monkeypatch, EVENING, limit=2)
    press(client, count=2)
    press(client, count=2)
    assert len(jobs_of(session)) == 2


def test_a_paused_account_is_never_listed_on(client, session, plan, monkeypatch):
    at(monkeypatch, EVENING)
    plan.enabled = False
    session.commit()
    press(client, count=3)
    assert jobs_of(session) == []


def test_a_suspension_pause_stops_everything(client, session, plan, monkeypatch):
    at(monkeypatch, EVENING)
    monkeypatch.setattr("app.config.vinted_paused", lambda: True)
    press(client, count=3)
    assert jobs_of(session) == []


def test_an_item_with_no_photos_is_skipped(client, session, plan, monkeypatch):
    """It would fail in the browser — better never to open it."""
    at(monkeypatch, EVENING)
    for photo in session.scalars(select(Photo)).all():
        session.delete(photo)
    session.commit()
    press(client, count=3)
    assert jobs_of(session) == []


def test_an_item_already_live_on_that_account_is_skipped(client, session, plan,
                                                         monkeypatch):
    at(monkeypatch, EVENING)
    item = session.scalars(select(Item).order_by(Item.sku)).first()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="77", account_id=plan.id,
                        status=ListingStatus.ACTIVE))
    session.commit()
    press(client, count=1)
    assert all(j.item_id != item.id for j in jobs_of(session))


def test_the_page_says_what_the_rations_are(client, plan):
    html = client.get("/plan").text
    assert "per account per day" in html
    assert "List next" in html


def test_both_buttons_are_offered(client, plan):
    html = client.get("/plan").text
    assert "List next" in html
    assert "List now" in html
    assert 'name="now"' in html


# ---- the override ----

def test_list_now_goes_outside_the_window(client, session, plan, monkeypatch):
    """A Saturday afternoon, or sat watching the browser work."""
    at(monkeypatch, AFTERNOON)
    press(client, count=2, now="1")
    assert len(jobs_of(session)) == 2
    assert entries_with(session, "waiting") == [], "nothing should be left waiting"


def test_the_override_does_not_lift_the_daily_cap(client, session, plan, monkeypatch):
    """It overrides WHEN, never HOW MANY — volume is what a commercial-selling
    restriction reads."""
    at(monkeypatch, AFTERNOON, limit=1)
    press(client, count=3, now="1")
    assert len(jobs_of(session)) == 1


def test_the_override_still_respects_a_paused_account(client, session, plan,
                                                      monkeypatch):
    at(monkeypatch, AFTERNOON)
    plan.enabled = False
    session.commit()
    press(client, count=2, now="1")
    assert jobs_of(session) == []


def test_the_override_still_respects_the_suspension_pause(client, session, plan,
                                                          monkeypatch):
    at(monkeypatch, AFTERNOON)
    monkeypatch.setattr("app.config.vinted_paused", lambda: True)
    press(client, count=2, now="1")
    assert jobs_of(session) == []


def test_without_the_override_the_same_press_waits(client, session, plan,
                                                   monkeypatch):
    """The default is unchanged — the button is an extra, not a replacement."""
    at(monkeypatch, AFTERNOON)
    press(client, count=2)
    assert jobs_of(session) == []
    assert len(entries_with(session, "waiting")) == 2


# ---- Sunday gets its own cap ----

SUNDAY_EVENING = datetime(2026, 9, 13, 19, 0)     # 13 Sep 2026 is a Sunday
FRIDAY_EVENING = datetime(2026, 9, 11, 19, 0)


def pacing_on(monkeypatch, when, cfg):
    """_pacing() reading a given config on a given day."""
    monkeypatch.setattr("app.config.load_yaml_live", lambda: {"vinted": cfg})
    monkeypatch.setattr("app.routes.plan.datetime",
                        type("D", (), {"now": staticmethod(lambda: when)}))
    from app.routes.plan import _pacing
    return _pacing()


def test_sunday_lifts_the_daily_cap(monkeypatch):
    cfg = {"plan_daily_limit": 3, "plan_daily_limit_sunday": 6,
           "plan_window_start": 18, "plan_window_end": 23}
    assert pacing_on(monkeypatch, SUNDAY_EVENING, cfg)["limit"] == 6


def test_every_other_day_keeps_the_ordinary_cap(monkeypatch):
    cfg = {"plan_daily_limit": 3, "plan_daily_limit_sunday": 6,
           "plan_window_start": 18, "plan_window_end": 23}
    assert pacing_on(monkeypatch, FRIDAY_EVENING, cfg)["limit"] == 3


def test_without_a_sunday_setting_nothing_changes(monkeypatch):
    cfg = {"plan_daily_limit": 3, "plan_window_start": 18, "plan_window_end": 23}
    assert pacing_on(monkeypatch, SUNDAY_EVENING, cfg)["limit"] == 3


def test_a_blank_sunday_setting_is_ignored(monkeypatch):
    """An emptied-out YAML value must not read as a cap of zero."""
    cfg = {"plan_daily_limit": 3, "plan_daily_limit_sunday": "",
           "plan_window_start": 18, "plan_window_end": 23}
    assert pacing_on(monkeypatch, SUNDAY_EVENING, cfg)["limit"] == 3
