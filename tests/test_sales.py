from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Platform,
)
from app.sales import process_sale


def _item_with_listings(session, qty=1, ebay=True, vinted=True):
    item = Item(sku="CL-SALE01", title="Test", quantity=qty, status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    if ebay:
        # sold_units=0 = already baselined, i.e. a listing whose offer we know
        # started empty. NULL would mean "unknown history" (see the baseline test)
        session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                            platform_listing_id="E1", offer_id="OF1",
                            sold_units=0, status=ListingStatus.ACTIVE))
    if vinted:
        session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                            platform_listing_id="V1", status=ListingStatus.ACTIVE))
    session.flush()
    return item


def test_a_sold_out_vinted_listing_is_no_longer_hidden(session):
    """'Hidden on Vinted' describes a live listing — once it sells there's
    nothing left to be hidden."""
    item = _item_with_listings(session, qty=1, ebay=False)
    item.hidden = True
    item.in_review = True
    session.flush()

    process_sale(session, Platform.VINTED, "V1", ebay_delist=None)

    assert item.hidden is False
    assert item.in_review is False


def test_a_hidden_item_still_live_on_another_vinted_account_stays_hidden(session):
    from app.accounts import add_account
    second = add_account(session, "second account")
    item = _item_with_listings(session, qty=2, ebay=False)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="V2", account_id=second.id,
                        status=ListingStatus.ACTIVE))
    item.hidden = True
    session.flush()

    process_sale(session, Platform.VINTED, "V1", ebay_delist=None)

    assert item.hidden is True  # V2 is still up, so the flag still means something


def test_vinted_sale_qty1_marks_sold_and_cross_delists_ebay(session):
    item = _item_with_listings(session, qty=1)
    delisted = []
    ok = process_sale(session, Platform.VINTED, "V1",
                      ebay_delist=lambda ref, account='': delisted.append(ref.listing_id))
    session.commit()
    session.refresh(item)
    assert ok is True
    assert item.quantity_sold == 1
    assert item.remaining == 0
    assert item.status == ItemStatus.SOLD
    # eBay auto-ended via the injected API delist
    assert delisted == ["E1"]
    ebay = next(l for l in item.listings if l.platform == Platform.EBAY)
    vinted = next(l for l in item.listings if l.platform == Platform.VINTED)
    assert ebay.status == ListingStatus.ENDED
    assert vinted.status == ListingStatus.SOLD


def test_an_ebay_sale_queues_the_vinted_delist(session):
    """Vinted has no API, so the delist can't happen inline — but it must not
    be left to the seller either: an item sold on eBay staying live on Vinted
    is the one place stock can still oversell. It goes in the queue."""
    from app.models import Job

    item = _item_with_listings(session, qty=1)
    delisted = []
    process_sale(session, Platform.EBAY, "E1",
                 ebay_delist=lambda ref, account='': delisted.append(ref.listing_id))
    session.commit()
    session.refresh(item)

    assert item.status == ItemStatus.SOLD
    assert delisted == []              # the eBay listing that sold, not re-ended
    vinted = next(l for l in item.listings if l.platform == Platform.VINTED)
    assert vinted.status == ListingStatus.ACTIVE   # until the browser job runs

    queued = session.scalars(session.query(Job).statement).all()
    assert [(j.item_id, j.action) for j in queued] == [(item.id, "vinted-delist")]


def test_a_second_sale_does_not_queue_the_delist_twice(session):
    from app.models import Job

    item = _item_with_listings(session, qty=1)
    process_sale(session, Platform.EBAY, "E1", ebay_delist=lambda r, account='': None)
    process_sale(session, Platform.EBAY, "E1", ebay_delist=lambda r, account='': None)
    session.commit()
    assert len(session.scalars(session.query(Job).statement).all()) == 1


def test_multi_quantity_decrements_without_selling_out(session):
    item = _item_with_listings(session, qty=3)
    delisted = []
    process_sale(session, Platform.VINTED, "V1",
                 ebay_delist=lambda ref, account='': delisted.append(ref.listing_id))
    session.commit()
    session.refresh(item)
    assert item.remaining == 2                 # 3 total - 1 sold
    assert item.quantity_sold == 1
    assert item.status == ItemStatus.LISTED    # not sold out
    assert item.needs_relist is True           # flagged for the auto-relist sweep
    assert delisted == []                      # eBay stays live
    ebay = next(l for l in item.listings if l.platform == Platform.EBAY)
    assert ebay.status == ListingStatus.ACTIVE


def test_sale_decrements_available_quantity_keeping_record(session):
    # new stock model: `quantity` IS the live count and a sale decrements it,
    # while quantity_sold is a separate lifetime record.
    item = _item_with_listings(session, qty=2, ebay=False, vinted=True)
    process_sale(session, Platform.VINTED, "V1")
    session.commit()
    session.refresh(item)
    assert item.quantity == 1          # available count went 2 -> 1
    assert item.quantity_sold == 1     # lifetime record
    assert item.remaining == 1
    assert item.status == ItemStatus.LISTED


def test_vinted_sale_with_stock_pushes_ebay_quantity(session, monkeypatch):
    from app.routes import ebay as ebayroutes

    pushed, asked_for = [], []

    class FakeAdapter:
        class auth:
            connected = True
        def update_quantity(self, sku, quantity, offer_id="", listing_id=""):
            pushed.append((sku, quantity, offer_id, listing_id))

    def fake_adapter(account=""):
        asked_for.append(account)          # routed to the listing's own account
        return FakeAdapter()
    monkeypatch.setattr(ebayroutes, "get_adapter", fake_adapter)

    item = _item_with_listings(session, qty=3)
    process_sale(session, Platform.VINTED, "V1", ebay_delist=lambda r, account='': None)
    session.commit()
    session.refresh(item)
    assert item.remaining == 2
    # eBay told about the Vinted sale, with both ids so the adapter can route
    assert pushed == [("CL-SALE01", 2, "OF1", "E1")]
    assert asked_for == [""]   # this listing carries no seller tag, so: default


def test_process_sale_is_idempotent(session):
    _item_with_listings(session, qty=1)
    assert process_sale(session, Platform.VINTED, "V1", ebay_delist=lambda r, account='': None) is True
    session.commit()
    # already sold -> no-op
    assert process_sale(session, Platform.VINTED, "V1", ebay_delist=lambda r, account='': None) is False


def test_process_sale_unknown_listing(session):
    assert process_sale(session, Platform.VINTED, "NOPE", ebay_delist=lambda r, account='': None) is False


def test_reconcile_ebay_multiquantity_counts_each_unit(session):
    # a 3-qty eBay listing: two units sell, then the last — each must count,
    # and the listing only ends when eBay is out of stock (the oversell fix)
    from app.sales import reconcile_ebay_sales
    from app.models import ListingStatus

    item = _item_with_listings(session, qty=3, vinted=False)  # eBay only, offer OF1
    session.commit()

    class FakeAdapter:
        def __init__(self, stock):
            self._stock = stock
        def offer_stock(self, offer_id):
            assert offer_id == "OF1"
            return self._stock

    # first poll: eBay reports 2 sold, 1 still available
    reconcile_ebay_sales(session, FakeAdapter({"sold": 2, "available": 1, "status": "ACTIVE"}))
    session.commit()
    session.refresh(item)
    assert item.quantity_sold == 2
    assert item.remaining == 1
    assert item.status == ItemStatus.LISTED
    ebay = next(l for l in item.listings if l.platform == Platform.EBAY)
    assert ebay.status == ListingStatus.ACTIVE          # NOT ended on first sale
    assert ebay.sold_units == 2

    # second poll: the last unit sells, eBay now out of stock
    reconcile_ebay_sales(session, FakeAdapter({"sold": 3, "available": 0, "status": "OUT_OF_STOCK"}))
    session.commit()
    session.refresh(item)
    assert item.quantity_sold == 3
    assert item.remaining == 0
    assert item.status == ItemStatus.SOLD
    ebay = next(l for l in item.listings if l.platform == Platform.EBAY)
    assert ebay.status == ListingStatus.SOLD

    # third poll (idempotent): no change, no double-count
    reconcile_ebay_sales(session, FakeAdapter({"sold": 3, "available": 0, "status": "OUT_OF_STOCK"}))
    session.commit()
    session.refresh(item)
    assert item.quantity_sold == 3


def test_reconcile_marks_externally_ended_ebay(session, monkeypatch):
    from app import scheduler

    item = _item_with_listings(session, qty=1, ebay=True, vinted=False)
    session.commit()

    class FakeAdapter:
        # "E1" is not in the active set (ended on eBay); the set is non-empty so
        # the blank-result safety guard doesn't fire.
        def active_listing_ids(self):
            return {"SOME_OTHER_ITEM"}

    n = scheduler.reconcile_ebay_listings(FakeAdapter())
    session.commit()
    session.refresh(item)
    assert n == 1
    ebay = next(l for l in item.listings if l.platform == Platform.EBAY)
    assert ebay.status == ListingStatus.ENDED
    assert item.status == ItemStatus.UNLISTED  # no other active listing


def test_reconcile_leaves_active_listings(session):
    from app import scheduler

    item = _item_with_listings(session, qty=1, ebay=True, vinted=False)
    session.commit()

    class FakeAdapter:
        def active_listing_ids(self):
            return {"E1"}  # still active on eBay

    assert scheduler.reconcile_ebay_listings(FakeAdapter()) == 0
    session.refresh(item)
    assert next(l for l in item.listings if l.platform == Platform.EBAY).status \
        == ListingStatus.ACTIVE


def test_reconcile_never_mass_ends_on_blank_or_failed_fetch(session):
    from app import scheduler
    from app.platforms.ebay.adapter import EbayError

    item = _item_with_listings(session, qty=1, ebay=True, vinted=False)
    session.commit()

    class EmptyAdapter:            # e.g. a transient empty response
        def active_listing_ids(self):
            return set()

    class FailingAdapter:          # e.g. quota/API error
        def active_listing_ids(self):
            raise EbayError("GetMyeBaySelling failed")

    for fake in (EmptyAdapter(), FailingAdapter()):
        assert scheduler.reconcile_ebay_listings(fake) == 0
        session.refresh(item)
        # the still-active listing must NOT be ended off a blank/failed fetch
        assert next(l for l in item.listings
                    if l.platform == Platform.EBAY).status == ListingStatus.ACTIVE


def test_an_offer_with_history_is_adopted_not_counted_as_new_sales(session):
    """eBay reuses an offer when you republish a SKU, so its soldQuantity is a
    LIFETIME figure. Reading it as new sales fired a burst of phantom sales:
    stock wiped, item forced sold, other listings ended, all from sales that
    happened months ago."""
    from app.models import Listing, ListingStatus, Platform
    from app.sales import reconcile_ebay_sales

    item = Item(sku="CL-REPUB", title="Republished", quantity=2,
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="E9", offer_id="OF9",
                        sold_units=None, status=ListingStatus.ACTIVE))
    session.flush()

    class Adapter:
        def offer_stock(self, offer_id):
            return {"sold": 3, "available": 2, "status": "ACTIVE"}

    # first sight: adopt 3 as the starting point, change nothing
    assert reconcile_ebay_sales(session, Adapter()) == 0
    session.commit()
    session.refresh(item)
    assert item.quantity_sold == 0
    assert item.remaining == 2
    assert item.status == ItemStatus.LISTED

    listing = next(l for l in item.listings if l.platform == Platform.EBAY)
    assert listing.sold_units == 3

    # a real sale after that still counts
    class SoldOneMore:
        def offer_stock(self, offer_id):
            return {"sold": 4, "available": 1, "status": "ACTIVE"}

    assert reconcile_ebay_sales(session, SoldOneMore()) == 1
    session.commit()
    session.refresh(item)
    assert item.quantity_sold == 1
    assert item.remaining == 1
