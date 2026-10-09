"""Work is only ever queued to an account that is running.

Paused means the app doesn't touch that login, and the worker skips its jobs.
So a job resolved ONTO a paused account never runs and never fails — it sits
"queued" with nothing on screen to say why. That is what happened re-queueing
two failed listings: with no Vinted history they fell through to the app
default, which is the blocked closed-account.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.accounts import default_account
from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform, VintedAccount)
from app.routes.queue import _vinted_account


@pytest.fixture()
def accounts(session):
    """The real shape: a paused account flagged as the default, two running."""
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
        existing.is_default = False
    dead = VintedAccount(label="closed-account", profile_dir="p0", enabled=False,
                         is_default=True)
    a = VintedAccount(label="seller-one", profile_dir="p1", enabled=True)
    b = VintedAccount(label="seller-two", profile_dir="p2", enabled=True)
    session.add_all([dead, a, b])
    session.commit()
    return dead, a, b


def make_item(session, sku="CL-NEW"):
    item = Item(sku=sku, title="Thing", price=Decimal("20"), quantity=1,
                condition=Condition.VERY_GOOD, status=ItemStatus.UNLISTED)
    session.add(item)
    session.commit()
    return item


def test_the_default_is_never_a_paused_account(session, accounts):
    dead, a, _b = accounts
    chosen = default_account(session)
    assert chosen is not None and chosen.enabled
    assert chosen.id != dead.id
    assert chosen.id == a.id, "the first running account"


def test_a_running_flagged_default_is_still_preferred(session, accounts):
    _dead, a, b = accounts
    b.is_default = True
    session.commit()
    assert default_account(session).id == b.id


def test_a_new_listing_never_goes_to_a_paused_account(session, accounts):
    """The exact bug: no Vinted history, so it fell through to the default."""
    dead, a, _b = accounts
    item = make_item(session)
    chosen = _vinted_account(session, "vinted-list", 0, item)
    assert chosen != dead.id
    assert chosen == a.id


def test_a_draft_is_routed_the_same_way(session, accounts):
    dead, _a, _b = accounts
    item = make_item(session)
    assert _vinted_account(session, "vinted-draft", 0, item) != dead.id


def test_an_explicit_account_is_still_honoured(session, accounts):
    """Choosing a paused account by hand is a deliberate act — the job waits
    for that account rather than being silently sent elsewhere."""
    dead, _a, _b = accounts
    item = make_item(session)
    assert _vinted_account(session, "vinted-list", dead.id, item) == dead.id


def test_a_relist_stays_on_the_account_its_listing_lives_on(session, accounts):
    """A relist acts on a listing that already exists. It belongs where that
    listing is and waits for the account to come back — moving it would post
    to the wrong wardrobe."""
    dead, _a, _b = accounts
    item = make_item(session, "CL-LIVE")
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="55", account_id=dead.id,
                        status=ListingStatus.ACTIVE))
    session.commit()
    assert _vinted_account(session, "vinted-relist", 0, item) == dead.id


def test_a_new_listing_for_an_item_last_seen_on_a_paused_account_moves(session,
                                                                      accounts):
    """Its old listing is on a blocked login; a fresh listing has to go
    somewhere that can actually take it."""
    dead, a, _b = accounts
    item = make_item(session, "CL-OLD")
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="56", account_id=dead.id,
                        status=ListingStatus.ENDED))
    session.commit()
    assert _vinted_account(session, "vinted-list", 0, item) == a.id


def test_an_ebay_job_carries_no_vinted_account(session, accounts):
    item = make_item(session)
    assert _vinted_account(session, "ebay-list", 0, item) is None
