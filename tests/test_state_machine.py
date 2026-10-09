import pytest

from app.models import InvalidTransition, Item, ItemStatus


def make_item() -> Item:
    return Item(sku="CL-TEST01", title="Test")


def test_draft_to_listed_sets_listed_at():
    item = make_item()
    item.status = ItemStatus.DRAFT
    item.transition_to(ItemStatus.LISTED)
    assert item.status == ItemStatus.LISTED
    assert item.listed_at is not None


def test_listed_to_sold_sets_sold_at():
    item = make_item()
    item.status = ItemStatus.LISTED
    item.transition_to(ItemStatus.SOLD)
    assert item.status == ItemStatus.SOLD
    assert item.sold_at is not None


def test_listed_to_delisted_and_relist():
    item = make_item()
    item.status = ItemStatus.LISTED
    item.transition_to(ItemStatus.DELISTED)
    assert item.status == ItemStatus.DELISTED
    item.transition_to(ItemStatus.LISTED)
    assert item.status == ItemStatus.LISTED


def test_draft_can_be_marked_sold_manually():
    item = make_item()
    item.transition_to(ItemStatus.SOLD)
    assert item.status == ItemStatus.SOLD


def test_sold_can_be_relisted_and_resets_dates():
    item = make_item()
    item.status = ItemStatus.LISTED
    item.transition_to(ItemStatus.SOLD)
    item.transition_to(ItemStatus.LISTED)
    assert item.status == ItemStatus.LISTED
    assert item.sold_at is None
    assert item.listed_at is not None


def test_sold_cannot_be_delisted():
    item = make_item()
    item.status = ItemStatus.SOLD
    with pytest.raises(InvalidTransition):
        item.transition_to(ItemStatus.DELISTED)


def test_draft_cannot_be_delisted():
    item = make_item()
    with pytest.raises(InvalidTransition):
        item.transition_to(ItemStatus.DELISTED)


def test_same_status_is_noop():
    item = make_item()
    item.transition_to(ItemStatus.DRAFT)
    assert item.status == ItemStatus.DRAFT
