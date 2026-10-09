"""The ended-listing sweep has to look at the connected account's listings.

It filtered on `seller_account == ""`, which matched nothing once listings
started carrying the account they live on — so listings ended on eBay stayed
"active" here for good, and stock looked live that wasn't.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import Item, Listing, ListingStatus, Platform
from app.scheduler import reconcile_ebay_listings


class Auth:
    connected = True

    def __init__(self, account):
        self.account = account


class Adapter:
    """An eBay account that reports which of its listings are still active."""

    def __init__(self, account, active):
        self.auth = Auth(account)
        self._active = set(active)

    def active_listing_ids(self):
        return self._active


def add(session, sku, listing_id, account):
    item = Item(sku=sku, title=sku, price=Decimal("10"), quantity=1)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id=listing_id, seller_account=account,
                        status=ListingStatus.ACTIVE))
    session.commit()
    return item


def status_of(session, listing_id):
    session.rollback()
    session.expire_all()
    return session.scalars(select(Listing).where(
        Listing.platform_listing_id == listing_id)).one().status


def test_a_listing_ended_on_ebay_is_ended_here(session, monkeypatch):
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-GONE", "111", "acct-a")
    # eBay reports a different listing as active, so 111 has ended.
    assert reconcile_ebay_listings(Adapter("acct-a", {"999"})) == 1
    assert status_of(session, "111") == ListingStatus.ENDED


def test_a_still_active_listing_is_left_alone(session, monkeypatch):
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-LIVE", "222", "acct-a")
    assert reconcile_ebay_listings(Adapter("acct-a", {"222"})) == 0
    assert status_of(session, "222") == ListingStatus.ACTIVE


def test_another_accounts_listing_is_never_ended(session, monkeypatch):
    """GetMyeBaySelling only reports the connected account, so a listing on
    the other account is missing data — not evidence that it ended."""
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-OTHER", "333", "acct-b")
    assert reconcile_ebay_listings(Adapter("acct-a", {"999"})) == 0
    assert status_of(session, "333") == ListingStatus.ACTIVE


def test_untagged_rows_belong_to_the_default_account(session, monkeypatch):
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-OLD", "444", "")
    assert reconcile_ebay_listings(Adapter("acct-a", {"999"})) == 1
    assert status_of(session, "444") == ListingStatus.ENDED


def test_untagged_rows_are_not_claimed_by_a_non_default_account(session, monkeypatch):
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-OLD2", "555", "")
    assert reconcile_ebay_listings(Adapter("acct-b", {"999"})) == 0
    assert status_of(session, "555") == ListingStatus.ACTIVE


def test_an_empty_active_set_ends_nothing(session, monkeypatch):
    """A failed or empty fetch must never mass-end the whole inventory."""
    monkeypatch.setattr("app.platforms.ebay.auth.default_account", lambda: "acct-a")
    add(session, "CL-SAFE", "666", "acct-a")
    assert reconcile_ebay_listings(Adapter("acct-a", set())) == 0
    assert status_of(session, "666") == ListingStatus.ACTIVE
