"""A listing missing from one wardrobe scrape is not proof it was deleted.

Vinted hid a restricted account's listings; they vanished from the scrape and
the reconcile ended 11 live listings that came back two days later. One absence
is now recorded and forgiven; a second ends the listing.
"""
from app.models import Item, ItemStatus, Listing, ListingStatus, Platform
from app.vinted_import import _reconcile_removed


def make(session, listing_id="111", account_id=None):
    item = Item(sku=f"CL-{listing_id}", title="A tee", status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    listing = Listing(item_id=item.id, platform=Platform.VINTED,
                      account_id=account_id, platform_listing_id=listing_id,
                      status=ListingStatus.ACTIVE)
    session.add(listing)
    session.flush()
    return item, listing


def test_a_first_absence_only_makes_a_note(session):
    item, listing = make(session)
    assert _reconcile_removed(session, set(), None) == 0
    assert listing.status == ListingStatus.ACTIVE
    assert listing.missing_since is not None
    assert item.status == ItemStatus.LISTED


def test_a_second_absence_ends_it(session):
    item, listing = make(session)
    _reconcile_removed(session, set(), None)
    assert _reconcile_removed(session, set(), None) == 1
    assert listing.status == ListingStatus.ENDED
    assert item.status == ItemStatus.UNLISTED


def test_coming_back_clears_the_note(session):
    """The restriction lifts, the listing reappears — and one later absence
    must not end it on the spot."""
    item, listing = make(session)
    _reconcile_removed(session, set(), None)
    assert listing.missing_since is not None

    _reconcile_removed(session, {"111"}, None)      # seen again
    assert listing.missing_since is None

    assert _reconcile_removed(session, set(), None) == 0
    assert listing.status == ListingStatus.ACTIVE


def test_a_listing_still_on_the_grid_is_untouched(session):
    item, listing = make(session)
    assert _reconcile_removed(session, {"111"}, None) == 0
    assert listing.status == ListingStatus.ACTIVE
    assert listing.missing_since is None
