"""A sale on one eBay account must take the copy down on the other.

The same stock is listed on both accounts for exposure, so every sale leaves a
live twin. The eBay sale path recorded the sale, marked the twin "sold" on a
later poll, and never ended it ON eBay — it passed ebay_delist=None, so the
cross-delist only sent a message. CL-Q0GRXV sold on ebay_seller_a on 12 Sep and its
copy on ebay-seller-b stayed live.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform)
from app.sales import _sold_out


class Recorder:
    """Stands in for the real delist call."""

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, ref, account=""):
        if self.fail:
            raise RuntimeError("eBay said no")
        self.calls.append((str(ref.listing_id), account, ref.offer_id))


class Quiet:
    def send(self, *_a, **_k):
        pass


@pytest.fixture()
def twinned(session):
    """One item, sold out, listed on both eBay accounts."""
    item = Item(sku="CL-TWIN", title="Secret Lair", price=Decimal("70"),
                quantity=0, quantity_sold=1, condition=Condition.NEW_WITHOUT_TAGS,
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    sold = Listing(item_id=item.id, platform=Platform.EBAY,
                   platform_listing_id="820088698867", seller_account="ebay_seller_a",
                   status=ListingStatus.ACTIVE, sold_units=1)
    twin = Listing(item_id=item.id, platform=Platform.EBAY,
                   platform_listing_id="287565365378", seller_account="ebay-seller-b",
                   offer_id="255847462011", status=ListingStatus.ACTIVE,
                   sold_units=0)
    session.add_all([sold, twin])
    session.commit()
    return item, sold, twin


def test_the_twin_is_ended_on_ebay_for_real(session, twinned):
    item, sold, twin = twinned
    delist = Recorder()
    _sold_out(session, sold, item, Quiet(), delist)
    session.commit()
    assert delist.calls, "the copy on the other account was never ended on eBay"
    listing_id, account, _offer = delist.calls[0]
    assert listing_id == "287565365378"
    assert account == "ebay-seller-b", "must act as the seller who owns it"


def test_the_twin_is_recorded_as_ended_not_sold(session, twinned):
    """It came down; it didn't take any money. Calling it sold invents a sale."""
    item, sold, twin = twinned
    _sold_out(session, sold, item, Quiet(), Recorder())
    session.commit()
    session.expire_all()
    assert twin.status == ListingStatus.ENDED
    assert sold.status == ListingStatus.SOLD, "this one did sell"


def test_a_twin_polled_later_is_not_marked_sold(session, twinned):
    """The reconcile loop reaches every listing of a sold-out item in turn.
    Reaching the twin must not record a second sale."""
    item, sold, twin = twinned
    _sold_out(session, sold, item, Quiet(), Recorder())
    session.commit()
    twin.status = ListingStatus.ACTIVE      # pretend the delist didn't stick
    session.commit()

    _sold_out(session, twin, item, Quiet(), Recorder())
    session.commit()
    session.expire_all()
    assert twin.status == ListingStatus.ENDED, "no units sold on it — not SOLD"


def test_without_a_delist_callable_nothing_is_claimed(session, twinned):
    """The old behaviour, kept for callers that have no eBay connection: the
    twin stays ACTIVE rather than being recorded as ended when it isn't."""
    item, sold, twin = twinned
    _sold_out(session, sold, item, Quiet(), None)
    session.commit()
    session.expire_all()
    assert twin.status == ListingStatus.ACTIVE


def test_a_failing_delist_leaves_the_twin_active(session, twinned):
    """An eBay error must not leave the app believing a live listing is down."""
    item, sold, twin = twinned
    _sold_out(session, sold, item, Quiet(), Recorder(fail=True))
    session.commit()
    session.expire_all()
    assert twin.status == ListingStatus.ACTIVE


def test_the_poll_passes_a_real_delist(monkeypatch):
    """The whole bug in one line: the scheduler used to hand None down."""
    import app.scheduler as sched
    seen = {}

    def fake_reconcile_sales(session, adapter, notifier=None, ebay_delist=None):
        seen["sales"] = ebay_delist
        return 0

    def fake_reconcile_orders(session, adapter, notifier=None, ebay_delist=None):
        seen["orders"] = ebay_delist
        return 0

    class Auth:
        connected = True
        account = "ebay_seller_a"

    class Adapter:
        auth = Auth()

        def active_listing_ids(self):
            return set()

    monkeypatch.setattr("app.routes.ebay.get_adapter", lambda account="": Adapter())
    monkeypatch.setattr("app.sales.reconcile_ebay_sales", fake_reconcile_sales)
    monkeypatch.setattr("app.sales.reconcile_ebay_orders", fake_reconcile_orders)
    sched.poll_ebay_sales()
    assert callable(seen.get("sales")), "reconcile_ebay_sales got no delist"
    assert callable(seen.get("orders")), "reconcile_ebay_orders got no delist"


def test_a_listing_with_no_offer_is_ended_by_listing_id(monkeypatch):
    """Half the live listings were made by hand on eBay and have no offer, so
    withdraw() raises on them. EndFixedPriceItem works off the listing id."""
    from app.platforms.base import ListingRef
    from app.routes.ebay import ebay_delist_any_account

    calls = []

    class Adapter:
        def delist(self, ref):
            calls.append(("withdraw", ref.offer_id))

        def end_listing(self, listing_id, reason="NotAvailable"):
            calls.append(("end", listing_id))

    monkeypatch.setattr("app.routes.ebay.get_adapter", lambda account="": Adapter())
    delist = ebay_delist_any_account()

    delist(ListingRef(platform=Platform.EBAY, listing_id="111", offer_id="offer-1"))
    delist(ListingRef(platform=Platform.EBAY, listing_id="222", offer_id=""))
    assert calls == [("withdraw", "offer-1"), ("end", "222")]
