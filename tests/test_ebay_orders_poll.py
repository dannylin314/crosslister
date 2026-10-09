"""Sales on listings with no offer id.

reconcile_ebay_sales asks the Inventory API for each offer's soldQuantity, so a
listing made by hand on eBay and linked here — 41 of 89 live ones — was never
polled at all. Two Arc'teryx pairs sold that way: stock stayed overstated and
the Vinted side was never cross-delisted.
"""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.models import (Item, ItemStatus, Listing, ListingStatus, Platform)
from app.platforms.base import SaleEvent
from app.sales import reconcile_ebay_orders


class Notifier:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)


class Adapter:
    """An eBay account whose orders we can dictate."""

    def __init__(self, events):
        self.events = events
        self.since = "unset"

    def check_sales(self, since=None):
        self.since = since
        return self.events


def sale(listing_id, quantity=1, order_id="o1"):
    return SaleEvent(platform=Platform.EBAY, listing_id=listing_id,
                     sold_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
                     sale_price=Decimal("70.00"), order_id=order_id,
                     quantity=quantity)


@pytest.fixture()
def stocked(session):
    """One item, quantity 3, on a hand-made listing with no offer id."""
    item = Item(sku="CL-HAND", title="Arc'teryx Vertex Alpine UK 12.5",
                price=Decimal("70.00"), quantity=3, quantity_sold=0,
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    listing = Listing(item_id=item.id, platform=Platform.EBAY,
                      platform_listing_id="820066615171", offer_id="",
                      seller_account="", status=ListingStatus.ACTIVE,
                      sold_units=None)
    session.add(listing)
    session.commit()
    return item, listing


def test_first_poll_adopts_a_baseline_and_counts_nothing(session, stocked):
    item, listing = stocked
    applied = reconcile_ebay_orders(session, Adapter([sale("820066615171")]),
                                    Notifier())
    assert applied == 0                 # a lifetime figure, not a new sale
    assert listing.sold_units == 1
    assert item.quantity == 3           # stock untouched


def test_a_later_sale_is_applied_to_stock(session, stocked):
    item, listing = stocked
    notifier = Notifier()
    reconcile_ebay_orders(session, Adapter([sale("820066615171")]), notifier)
    reconcile_ebay_orders(
        session, Adapter([sale("820066615171"), sale("820066615171", order_id="o2")]),
        notifier)
    assert item.quantity == 2           # one unit gone
    assert item.quantity_sold == 1
    assert listing.sold_units == 2
    assert any("SOLD on eBay" in m for m in notifier.messages)


def test_polling_twice_with_the_same_orders_changes_nothing(session, stocked):
    item, listing = stocked
    orders = [sale("820066615171"), sale("820066615171", order_id="o2")]
    reconcile_ebay_orders(session, Adapter(orders[:1]), Notifier())
    reconcile_ebay_orders(session, Adapter(orders), Notifier())
    before = (item.quantity, item.quantity_sold)
    reconcile_ebay_orders(session, Adapter(orders), Notifier())
    assert (item.quantity, item.quantity_sold) == before


def test_a_line_item_of_two_counts_as_two_units(session, stocked):
    item, listing = stocked
    listing.sold_units = 0                       # already baselined
    session.commit()
    reconcile_ebay_orders(session, Adapter([sale("820066615171", quantity=2)]),
                          Notifier())
    assert item.quantity_sold == 2
    assert item.quantity == 1


def test_selling_the_last_unit_marks_the_item_sold(session, stocked):
    item, listing = stocked
    item.quantity = 1
    listing.sold_units = 0
    session.commit()
    reconcile_ebay_orders(session, Adapter([sale("820066615171")]), Notifier())
    assert item.status == ItemStatus.SOLD
    assert listing.status == ListingStatus.SOLD


def test_listings_with_an_offer_are_left_to_the_offer_poll(session):
    """Both paths counting the same listing would double-count every sale."""
    item = Item(sku="CL-OFFER", title="Has an offer", price=Decimal("10.00"),
                quantity=1, quantity_sold=0, status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="111", offer_id="255843071011",
                        status=ListingStatus.ACTIVE, sold_units=0))
    session.commit()
    adapter = Adapter([sale("111")])
    assert reconcile_ebay_orders(session, adapter, Notifier()) == 0
    assert adapter.since == "unset"          # never even asked
    assert item.quantity == 1


def test_orders_for_other_listings_are_ignored(session, stocked):
    item, listing = stocked
    listing.sold_units = 0
    session.commit()
    reconcile_ebay_orders(session, Adapter([sale("999999999")]), Notifier())
    assert item.quantity == 3
    assert item.quantity_sold == 0


def test_an_account_that_errors_doesnt_stop_the_poll(session, stocked):
    item, listing = stocked

    class Broken(Adapter):
        def check_sales(self, since=None):
            raise RuntimeError("token expired")

    assert reconcile_ebay_orders(session, Broken([]), Notifier()) == 0
    assert item.quantity == 3                # nothing guessed at
