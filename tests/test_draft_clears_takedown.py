"""A saved draft is the work the warning was asking for.

Items pulled off a blocked account get flagged "needs new photos, relist on
another account" and parked in delisted. Once a draft exists for one, the
warning is stale and the item is a draft again - leaving it flagged means the
inventory keeps asking for work that's already done.
"""
import pytest

from app.models import (ALLOWED_TRANSITIONS, InvalidTransition, Item, ItemStatus,
                        Listing, ListingStatus, Platform)
from app.routes.vinted import _record_vinted_draft

FLAG = "Vinted: account blocked - needs new photos, relist on another account"


def make(session, **kw):
    item = Item(sku=kw.pop("sku", "CL-TEST01"), title="A tee", **kw)
    session.add(item)
    session.flush()
    return item


def test_a_delisted_item_may_be_redrafted():
    assert ItemStatus.DRAFT in ALLOWED_TRANSITIONS[ItemStatus.DELISTED]


def test_a_draft_clears_the_relist_warning(session):
    item = make(session, status=ItemStatus.DELISTED, takedown_reason=FLAG)
    _record_vinted_draft(session, item, None)
    assert item.takedown_reason == ""


def test_a_draft_moves_it_out_of_delisted(session):
    item = make(session, status=ItemStatus.DELISTED, takedown_reason=FLAG)
    _record_vinted_draft(session, item, None)
    assert item.status == ItemStatus.DRAFT


def test_the_draft_marker_is_recorded(session):
    item = make(session, status=ItemStatus.DELISTED)
    _record_vinted_draft(session, item, None)
    session.flush()
    assert [l.status for l in item.listings] == [ListingStatus.DRAFT]


def test_a_second_draft_on_the_same_account_adds_nothing(session):
    item = make(session, status=ItemStatus.DELISTED)
    _record_vinted_draft(session, item, None)
    session.flush()
    _record_vinted_draft(session, item, None)
    session.flush()
    assert len(item.listings) == 1


def test_a_takedown_for_another_reason_is_left_alone(session):
    """Drafting a listing doesn't answer a counterfeit flag."""
    item = make(session, status=ItemStatus.DELISTED,
                takedown_reason="Vinted: potential counterfeit")
    _record_vinted_draft(session, item, None)
    assert item.takedown_reason == "Vinted: potential counterfeit"


def test_a_listed_item_is_not_dragged_back_to_draft(session):
    """An item live somewhere else stays listed - the draft is extra, not a
    replacement."""
    item = make(session, status=ItemStatus.LISTED)
    _record_vinted_draft(session, item, None)
    assert item.status == ItemStatus.LISTED


def test_listed_to_draft_is_still_refused(session):
    item = make(session, status=ItemStatus.LISTED)
    with pytest.raises(InvalidTransition):
        item.transition_to(ItemStatus.DRAFT)
