"""Deleting an item is refused by what exists on the platform, not by a flag.

The guard used to read item.status == LISTED. A publish the app couldn't
confirm leaves an item marked "listed" carrying no listing at all — and when
the next wardrobe import creates a duplicate for that same listing, the
duplicate is exactly what you need to delete. The app refused, with a message
about a listing that wasn't there.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform)


def add_item(session, sku, status=ItemStatus.UNLISTED):
    item = Item(sku=sku, title=f"Thing {sku}", price=Decimal("20"), quantity=1,
                condition=Condition.VERY_GOOD, status=status)
    session.add(item)
    session.commit()
    return item


def gone(session, sku) -> bool:
    session.rollback()
    session.expire_all()
    return session.scalars(select(Item).where(Item.sku == sku)).first() is None


def test_an_item_marked_listed_with_no_listing_can_be_deleted(client, session):
    """The orphan case. Nothing exists on Vinted to lose."""
    item = add_item(session, "CL-ORPHAN", ItemStatus.LISTED)
    client.post(f"/items/{item.id}/delete", follow_redirects=False)
    assert gone(session, "CL-ORPHAN")


def test_an_item_with_a_live_listing_is_still_refused(client, session):
    item = add_item(session, "CL-LIVE", ItemStatus.LISTED)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="123", status=ListingStatus.ACTIVE))
    session.commit()
    response = client.post(f"/items/{item.id}/delete", follow_redirects=False)
    assert not gone(session, "CL-LIVE")
    assert "still+listed" in response.headers["location"].replace("%20", "+")


def test_a_draft_on_the_platform_also_protects_it(client, session):
    """A draft exists on Vinted too — losing its id strands it there."""
    item = add_item(session, "CL-DRAFT", ItemStatus.LISTED)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="456", status=ListingStatus.DRAFT))
    session.commit()
    client.post(f"/items/{item.id}/delete", follow_redirects=False)
    assert not gone(session, "CL-DRAFT")


def test_an_ended_listing_does_not_protect_it(client, session):
    """It's already down — there is nothing live to lose."""
    item = add_item(session, "CL-ENDED", ItemStatus.LISTED)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="789", status=ListingStatus.ENDED))
    session.commit()
    client.post(f"/items/{item.id}/delete", follow_redirects=False)
    assert gone(session, "CL-ENDED")


def test_an_ordinary_unlisted_item_still_deletes(client, session):
    item = add_item(session, "CL-PLAIN")
    client.post(f"/items/{item.id}/delete", follow_redirects=False)
    assert gone(session, "CL-PLAIN")
