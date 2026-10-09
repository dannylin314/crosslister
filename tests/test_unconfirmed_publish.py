"""A publish the app couldn't confirm must still be findable.

"Not confirmed" does not mean "not published" — the listing is usually live,
the app just never saw its id. Three happened in three days (CL-RL9NFT,
CL-VOWFUL, CL-FKCOF9), and one came back as a DUPLICATE ITEM: the next
wardrobe import met the unknown listing, had nothing to match it to, and
created CL-SLDDLB beside CL-RL9NFT with photos scraped back off Vinted.

Two defences, in order:
  - re-read the profile grid a few times before declaring it unconfirmed;
  - failing that, leave the marker the importer's matchers look for.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform, VintedAccount)


# ---- the profile grid is re-read before giving up ----

class Adapter:
    """Just enough of VintedAdapter to drive the re-read loop."""

    def __init__(self, appears_on_attempt):
        self.appears_on = appears_on_attempt
        self.reads = 0

    def _newest_from_profile(self, _page, expect_title=""):
        self.reads += 1
        if self.reads >= self.appears_on:
            return "999", "https://www.vinted.co.uk/items/999"
        return "", ""


def confirm(adapter):
    """The loop as the adapter runs it."""
    listing_id, url = "", ""
    for _attempt in range(3):
        if listing_id:
            break
        listing_id, url = adapter._newest_from_profile(None, expect_title="T")
    return listing_id


def test_a_grid_that_lags_one_read_is_still_caught():
    a = Adapter(appears_on_attempt=2)
    assert confirm(a) == "999"
    assert a.reads == 2


def test_a_grid_that_lags_two_reads_is_still_caught():
    a = Adapter(appears_on_attempt=3)
    assert confirm(a) == "999"


def test_it_does_not_read_for_ever():
    a = Adapter(appears_on_attempt=99)
    assert confirm(a) == ""
    assert a.reads == 3, "three reads, then it gives up"


def test_the_first_read_is_enough_when_the_grid_is_current():
    a = Adapter(appears_on_attempt=1)
    assert confirm(a) == "999"
    assert a.reads == 1, "no extra reads on the happy path"


# ---- the marker that stops a duplicate ----

@pytest.fixture()
def account(session):
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    a = VintedAccount(label="seller-one", profile_dir="p1", enabled=True,
                      is_default=True)
    session.add(a)
    session.commit()
    return a


def make_item(session, sku, status=ItemStatus.UNLISTED):
    item = Item(sku=sku, title=f"Carhartt Shorts {sku}", price=Decimal("20"),
                quantity=1, condition=Condition.VERY_GOOD, status=status)
    session.add(item)
    session.commit()
    return item


def mark(session, item, account):
    from app.routes.vinted import _record_vinted_draft
    _record_vinted_draft(session, item, account.id)
    session.commit()


def test_an_item_with_no_vinted_history_gets_a_marker(session, account):
    """CL-RL9NFT's exact shape: nothing for the importer to match on."""
    item = make_item(session, "CL-NOHIST")
    assert not [l for l in item.listings if l.platform == Platform.VINTED]
    mark(session, item, account)
    drafts = [l for l in item.listings if l.platform == Platform.VINTED
              and l.status == ListingStatus.DRAFT]
    assert len(drafts) == 1
    assert drafts[0].platform_listing_id == "", "a marker, not a real listing"
    assert drafts[0].account_id == account.id


def test_the_importer_links_the_marker_instead_of_duplicating(session, account):
    """The whole point: the unknown listing finds its item."""
    from app.vinted_import import _match_vinted_draft

    item = make_item(session, "CL-NOHIST")
    mark(session, item, account)
    found = _match_vinted_draft(session, item.title, account.id)
    assert found is not None, "the import would have created a duplicate item"
    matched_item, _listing = found
    assert matched_item.id == item.id


def test_the_marker_is_per_account(session, account):
    """A draft sitting in account A is not what account B just published."""
    from app.vinted_import import _match_vinted_draft

    other = VintedAccount(label="seller-two", profile_dir="p2", enabled=True)
    session.add(other)
    session.commit()
    item = make_item(session, "CL-NOHIST")
    mark(session, item, account)
    assert _match_vinted_draft(session, item.title, other.id) is None


def test_marking_twice_leaves_one_marker(session, account):
    item = make_item(session, "CL-NOHIST")
    mark(session, item, account)
    mark(session, item, account)
    drafts = [l for l in item.listings if l.platform == Platform.VINTED
              and l.status == ListingStatus.DRAFT]
    assert len(drafts) == 1


def test_an_item_with_previous_listings_needs_no_marker(session, account):
    """The relist matcher already covers these — CL-VOWFUL and CL-FKCOF9 both
    had ended listings, which is why only CL-RL9NFT duplicated."""
    from app.vinted_import import _match_relisted_item

    item = make_item(session, "CL-PRIOR")
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="111", account_id=account.id,
                        status=ListingStatus.ENDED))
    session.commit()
    assert _match_relisted_item(session, item.title) is not None
