"""A draft on the wardrobe grid must not import as a live listing.

Vinted shows your own unpublished drafts in your wardrobe with a "Draft" badge.
They have an item id and a card like anything else, so the import used to link
them as published listings — 34 drafts came back marked live in one run.
"""
from app.models import (Item, ItemStatus, Listing, ListingStatus, Platform)
from app.vinted_import import sync_wardrobe


def draft_card(listing_id="900", title="A drafted tee"):
    return {"id": listing_id, "title": title, "price": "£20.00", "url": "u",
            "img": "", "draft": True, "details": {"title": title}}


def test_a_draft_card_does_not_import_as_a_live_listing(session):
    stats = sync_wardrobe(session, [draft_card()], fetch_bytes=lambda url: b"")
    assert stats["imported"] == 0
    live = [l for l in session.query(Listing).all()
            if l.status == ListingStatus.ACTIVE]
    assert live == []


def test_a_draft_card_is_recorded_against_the_pending_marker(session):
    """So publishing it later links to the item it was drafted from."""
    item = Item(sku="CL-D1", title="A drafted tee", status=ItemStatus.UNLISTED)
    session.add(item)
    session.flush()
    marker = Listing(item_id=item.id, platform=Platform.VINTED,
                     platform_listing_id="", status=ListingStatus.DRAFT)
    session.add(marker)
    session.flush()

    sync_wardrobe(session, [draft_card()], fetch_bytes=lambda url: b"")

    assert marker.platform_listing_id == "900"
    assert marker.status == ListingStatus.DRAFT
    assert item.status == ItemStatus.UNLISTED   # a draft isn't listed


def test_a_listing_wrongly_marked_live_is_put_back(session):
    item = Item(sku="CL-D2", title="A drafted tee", status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="900", status=ListingStatus.ACTIVE))
    session.flush()

    sync_wardrobe(session, [draft_card()], fetch_bytes=lambda url: b"")

    listing = session.query(Listing).filter_by(platform_listing_id="900").one()
    assert listing.status == ListingStatus.DRAFT


def test_an_ordinary_card_still_imports(session):
    """The draft rule must not stop normal listings coming in."""
    card = dict(draft_card("901", "A live tee"), draft=False)
    stats = sync_wardrobe(session, [card], fetch_bytes=lambda url: b"")
    assert stats["imported"] == 1
    listing = session.query(Listing).filter_by(platform_listing_id="901").one()
    assert listing.status == ListingStatus.ACTIVE
