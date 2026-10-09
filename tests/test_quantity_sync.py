"""Stock is pushed to EVERY eBay listing of an item, not just the first.

The same stock sits on both seller accounts for exposure. Pushing the new
count to only one left the other advertising the old figure — one unit left,
two listings each saying more are available, and the second sale is an
oversell. CL-U1AQ8U was in exactly that state: 1 left, live on ebay_seller_a and
ebay-seller-b.
"""
from decimal import Decimal

import pytest

from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform)
from app.sales import push_ebay_quantity


class Adapter:
    def __init__(self, account, connected=True, fail=False):
        self.account, self.fail = account, fail
        self.auth = type("A", (), {"connected": connected})()
        self.calls = []

    def update_quantity(self, sku, quantity, offer_id="", listing_id=""):
        if self.fail:
            raise RuntimeError("eBay said no")
        self.calls.append((sku, quantity, offer_id, listing_id))


class Quiet:
    def send(self, *_a, **_k):
        pass


@pytest.fixture()
def twinned(session):
    """One unit left, live on both eBay accounts (and on Vinted)."""
    item = Item(sku="CL-U1AQ8U", title="Narciso Rodriguez For Him",
                price=Decimal("30"), quantity=1, quantity_sold=3,
                condition=Condition.NEW_WITHOUT_TAGS, status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add_all([
        Listing(item_id=item.id, platform=Platform.EBAY,
                platform_listing_id="820051140135", seller_account="ebay_seller_a",
                status=ListingStatus.ACTIVE),
        Listing(item_id=item.id, platform=Platform.EBAY,
                platform_listing_id="287565353603", seller_account="ebay-seller-b",
                offer_id="255843322011", status=ListingStatus.ACTIVE),
        Listing(item_id=item.id, platform=Platform.VINTED,
                platform_listing_id="9799972858", status=ListingStatus.ACTIVE),
        Listing(item_id=item.id, platform=Platform.EBAY,
                platform_listing_id="111111", seller_account="ebay_seller_a",
                status=ListingStatus.ENDED),
    ])
    session.commit()
    return item


def wire(monkeypatch, adapters):
    from app.routes import ebay as ebay_routes
    monkeypatch.setattr(ebay_routes, "get_adapter",
                        lambda account="": adapters[account])
    return adapters


def test_both_accounts_are_updated(session, twinned, monkeypatch):
    adapters = wire(monkeypatch, {"ebay_seller_a": Adapter("ebay_seller_a"),
                                  "ebay-seller-b": Adapter("ebay-seller-b")})
    assert push_ebay_quantity(session, twinned, Quiet()) is True
    assert [c[1] for c in adapters["ebay_seller_a"].calls] == [1]
    assert [c[1] for c in adapters["ebay-seller-b"].calls] == [1]


def test_each_listing_is_updated_as_its_own_seller(session, twinned, monkeypatch):
    """One account's token cannot touch the other's listing."""
    adapters = wire(monkeypatch, {"ebay_seller_a": Adapter("ebay_seller_a"),
                                  "ebay-seller-b": Adapter("ebay-seller-b")})
    push_ebay_quantity(session, twinned, Quiet())
    assert adapters["ebay_seller_a"].calls[0][3] == "820051140135"
    assert adapters["ebay-seller-b"].calls[0][3] == "287565353603"


def test_the_offer_id_travels_with_its_own_listing(session, twinned, monkeypatch):
    """Only one of the two has an offer; sending it with the wrong listing
    would update the wrong thing."""
    adapters = wire(monkeypatch, {"ebay_seller_a": Adapter("ebay_seller_a"),
                                  "ebay-seller-b": Adapter("ebay-seller-b")})
    push_ebay_quantity(session, twinned, Quiet())
    assert adapters["ebay_seller_a"].calls[0][2] == ""
    assert adapters["ebay-seller-b"].calls[0][2] == "255843322011"


def test_an_ended_listing_is_left_alone(session, twinned, monkeypatch):
    adapters = wire(monkeypatch, {"ebay_seller_a": Adapter("ebay_seller_a"),
                                  "ebay-seller-b": Adapter("ebay-seller-b")})
    push_ebay_quantity(session, twinned, Quiet())
    assert all(c[3] != "111111" for c in adapters["ebay_seller_a"].calls)


def test_one_account_failing_still_updates_the_other(session, twinned, monkeypatch):
    """Leaving the reachable listing stale because the other errored would be
    the worst of both."""
    adapters = wire(monkeypatch, {"ebay_seller_a": Adapter("ebay_seller_a", fail=True),
                                  "ebay-seller-b": Adapter("ebay-seller-b")})
    assert push_ebay_quantity(session, twinned, Quiet()) is False
    assert [c[1] for c in adapters["ebay-seller-b"].calls] == [1]


def test_a_disconnected_account_does_not_count_as_success(session, twinned,
                                                          monkeypatch):
    adapters = wire(monkeypatch,
                    {"ebay_seller_a": Adapter("ebay_seller_a", connected=False),
                     "ebay-seller-b": Adapter("ebay-seller-b")})
    assert push_ebay_quantity(session, twinned, Quiet()) is False
    assert adapters["ebay_seller_a"].calls == []


def test_no_ebay_listing_is_a_no_op(session, monkeypatch):
    item = Item(sku="CL-VONLY", title="Vinted only", price=Decimal("10"),
                quantity=1, condition=Condition.VERY_GOOD,
                status=ItemStatus.LISTED)
    session.add(item)
    session.commit()
    assert push_ebay_quantity(session, item, Quiet()) is False
