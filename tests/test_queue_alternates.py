"""Vinted jobs alternate between the accounts.

Six listings going up one wardrobe after another, then six on the next, reads
as a bulk operation to anyone looking. Alternating is a preference, though —
never a reason to stall a queue that only has work for one account.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.jobs import _next_queued
from app.models import (Condition, Item, ItemStatus, Job, VintedAccount,
                        utcnow)


@pytest.fixture()
def accounts(session):
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    a = VintedAccount(label="seller-one", profile_dir="p1", enabled=True)
    b = VintedAccount(label="seller-two", profile_dir="p2", enabled=True)
    session.add_all([a, b])
    session.commit()
    return a, b


def item_for(session, sku):
    item = Item(sku=sku, title=f"Thing {sku}", price=Decimal("20"), quantity=1,
                condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED)
    session.add(item)
    session.flush()
    return item


def queue(session, sku, account, action="vinted-list", minutes=0):
    """A queued job, created `minutes` after the epoch of this test."""
    job = Job(item_id=item_for(session, sku).id, action=action, status="queued",
              account_id=account.id,
              created_at=datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)
              + timedelta(minutes=minutes))
    session.add(job)
    session.commit()
    return job


def ran(session, job, account, when_minutes=0):
    """Mark a job as having run on an account."""
    job.status = "done"
    job.account_id = account.id
    job.started_at = (datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)
                      + timedelta(minutes=when_minutes))
    session.commit()


def sku_of(session, picked):
    job = session.get(Job, picked[0])
    return session.get(Item, job.item_id).sku


def test_the_other_account_goes_next(session, accounts):
    """Three queued on A then three on B must not run A,A,A,B,B,B."""
    a, b = accounts
    first = queue(session, "CL-A1", a, minutes=0)
    queue(session, "CL-A2", a, minutes=1)
    queue(session, "CL-B1", b, minutes=2)

    ran(session, first, a, when_minutes=0)          # A has just run
    assert sku_of(session, _next_queued()) == "CL-B1"


def test_it_keeps_alternating(session, accounts):
    a, b = accounts
    ja1 = queue(session, "CL-A1", a, minutes=0)
    queue(session, "CL-A2", a, minutes=1)
    jb1 = queue(session, "CL-B1", b, minutes=2)
    queue(session, "CL-B2", b, minutes=3)

    ran(session, ja1, a, when_minutes=0)
    assert sku_of(session, _next_queued()) == "CL-B1"
    ran(session, jb1, b, when_minutes=20)
    assert sku_of(session, _next_queued()) == "CL-A2"


def test_one_account_alone_still_drains_in_order(session, accounts):
    """Alternating is a preference, not a gate — a queue with work for only
    one account must not stall."""
    a, _b = accounts
    first = queue(session, "CL-A1", a, minutes=0)
    queue(session, "CL-A2", a, minutes=1)
    queue(session, "CL-A3", a, minutes=2)

    ran(session, first, a, when_minutes=0)
    assert sku_of(session, _next_queued()) == "CL-A2"


def test_with_nothing_run_yet_queue_order_wins(session, accounts):
    a, b = accounts
    queue(session, "CL-A1", a, minutes=0)
    queue(session, "CL-B1", b, minutes=1)
    assert sku_of(session, _next_queued()) == "CL-A1"


def test_a_paused_account_is_skipped_not_alternated_to(session, accounts):
    """The other account being paused must not hold up the one that works."""
    a, b = accounts
    first = queue(session, "CL-A1", a, minutes=0)
    queue(session, "CL-B1", b, minutes=1)
    queue(session, "CL-A2", a, minutes=2)
    b.enabled = False
    ran(session, first, a, when_minutes=0)
    assert sku_of(session, _next_queued()) == "CL-A2"


def test_an_ebay_job_is_not_subject_to_alternation(session, accounts):
    """eBay is an API with no ban risk and carries no Vinted account."""
    a, _b = accounts
    first = queue(session, "CL-A1", a, minutes=0)
    ebay = Job(item_id=item_for(session, "CL-E1").id, action="ebay-list",
               status="queued",
               created_at=datetime(2026, 9, 13, 12, 1, tzinfo=timezone.utc))
    session.add(ebay)
    session.commit()
    ran(session, first, a, when_minutes=0)
    assert sku_of(session, _next_queued()) == "CL-E1"


def test_the_gap_is_a_real_range():
    """Identical bounds made random.uniform a constant, and listings on an
    exact cadence are their own signature."""
    from app.jobs import _gap_seconds
    gaps = {round(_gap_seconds("vinted-list")) for _ in range(40)}
    assert len(gaps) > 1, "the gap never varies"
    assert min(gaps) >= 900 and max(gaps) <= 1800, sorted(gaps)[:3]


def test_ebay_keeps_its_near_instant_gap():
    from app.jobs import _gap_seconds
    assert _gap_seconds("ebay-list") <= 5
