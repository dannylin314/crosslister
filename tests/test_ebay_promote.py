"""Promoted Listings across two seller accounts.

Two things left listings live and unpromoted with nothing to show for it:
promotion only ever ran at publish time, so anything listed before it was
switched on was never promoted; and the campaign id was cached in ONE shared
file, so the second account kept trying to attach ads to a campaign belonging
to the first — the same mistake the business-policy cache made.
"""
import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import (Condition, Item, ItemStatus, Listing, ListingStatus,
                        Platform)
from app.platforms.ebay.adapter import EbayAdapter


# ---- the campaign cache is per account ----

class Auth:
    def __init__(self, account):
        self.account = account


def adapter_for(account):
    a = EbayAdapter.__new__(EbayAdapter)
    a.auth = Auth(account)
    return a


def test_each_account_caches_its_own_campaign(tmp_path, monkeypatch):
    """A campaign belongs to the seller who made it, so the id must not be
    shared. Reading the other account's id had every ad rejected."""
    monkeypatch.setattr("app.paths.data_dir", lambda: tmp_path)
    (tmp_path / "ebay_campaign_ebay_seller_a.json").write_text(
        json.dumps({"campaign_id": "111"}), encoding="utf-8")
    (tmp_path / "ebay_campaign_ebay-seller-b.json").write_text(
        json.dumps({"campaign_id": "222"}), encoding="utf-8")

    assert adapter_for("ebay_seller_a")._ensure_campaign() == "111"
    assert adapter_for("ebay-seller-b")._ensure_campaign() == "222"


def test_one_accounts_campaign_is_not_read_by_the_other(tmp_path, monkeypatch):
    """With only the first account's file present, the second must NOT pick it
    up — it has to go and find or create its own."""
    monkeypatch.setattr("app.paths.data_dir", lambda: tmp_path)
    (tmp_path / "ebay_campaign_ebay_seller_a.json").write_text(
        json.dumps({"campaign_id": "111"}), encoding="utf-8")

    asked = []
    other = adapter_for("ebay-seller-b")
    other.settings = type("S", (), {"marketplace_id": "EBAY_GB"})()
    other._request = lambda *a, **k: asked.append(a) or _NoCampaigns()
    try:
        other._ensure_campaign()
    except Exception:
        pass
    assert asked, "it read the other account's cached campaign instead of asking eBay"


class _NoCampaigns:
    status_code = 200
    headers: dict = {}

    def json(self):
        return {"campaigns": []}


# ---- promoting what is already live ----

class Adapter:
    def __init__(self, fail_on=()):
        self.calls, self.fail_on = [], set(fail_on)

    def promote(self, sku, rate, listing_id=""):
        if sku in self.fail_on:
            raise RuntimeError("eBay said no")
        self.calls.append((sku, rate, listing_id))


@pytest.fixture()
def live(session):
    """Two live listings on different accounts, plus one already ended."""
    made = {}
    for sku, listing_id, account, status in (
            ("CL-ONE", "820000000001", "ebay_seller_a", ListingStatus.ACTIVE),
            ("CL-TWO", "287000000002", "ebay-seller-b", ListingStatus.ACTIVE),
            ("CL-OLD", "820000000003", "ebay_seller_a", ListingStatus.ENDED)):
        item = Item(sku=sku, title=f"Thing {sku}", price=Decimal("20"), quantity=1,
                    condition=Condition.VERY_GOOD, status=ItemStatus.LISTED)
        session.add(item)
        session.flush()
        session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                            platform_listing_id=listing_id, seller_account=account,
                            status=status))
        made[sku] = item
    session.commit()
    return made


def run(monkeypatch, account="", adapters=None):
    from app.routes import ebay as ebay_routes
    adapters = adapters if adapters is not None else {}

    def get_adapter(seller=""):
        return adapters.setdefault(seller, Adapter())

    monkeypatch.setattr(ebay_routes, "get_adapter", get_adapter)
    stats = ebay_routes.promote_active_listings(account)
    return stats, adapters


def test_every_live_listing_is_promoted(session, live, monkeypatch):
    stats, adapters = run(monkeypatch)
    assert stats["promoted"] == 2
    promoted = {sku for a in adapters.values() for sku, _r, _l in a.calls}
    assert promoted == {"CL-ONE", "CL-TWO"}


def test_an_ended_listing_is_left_alone(session, live, monkeypatch):
    _stats, adapters = run(monkeypatch)
    promoted = {sku for a in adapters.values() for sku, _r, _l in a.calls}
    assert "CL-OLD" not in promoted


def test_each_listing_is_promoted_as_its_own_seller(session, live, monkeypatch):
    """Promoting one account's listing while authenticated as the other is the
    bug this whole thing exists to avoid."""
    _stats, adapters = run(monkeypatch)
    assert [c[0] for c in adapters["ebay_seller_a"].calls] == ["CL-ONE"]
    assert [c[0] for c in adapters["ebay-seller-b"].calls] == ["CL-TWO"]


def test_it_can_be_narrowed_to_one_account(session, live, monkeypatch):
    stats, adapters = run(monkeypatch, account="ebay-seller-b")
    assert stats["promoted"] == 1
    assert [c[0] for c in adapters["ebay-seller-b"].calls] == ["CL-TWO"]


def test_one_failure_does_not_stop_the_rest(session, live, monkeypatch):
    adapters = {"ebay_seller_a": Adapter(fail_on=["CL-ONE"]), "ebay-seller-b": Adapter()}
    stats, _ = run(monkeypatch, adapters=adapters)
    assert stats == {"promoted": 1, "failed": 1, "skipped": 0}
    assert [c[0] for c in adapters["ebay-seller-b"].calls] == ["CL-TWO"]


def test_the_configured_ad_rate_is_used(session, live, monkeypatch):
    _stats, adapters = run(monkeypatch)
    from app.config import ebay_settings
    rate = ebay_settings().promote_ad_rate
    assert all(call[1] == rate for a in adapters.values() for call in a.calls)


# ---- falling back to the listing id ----

class Promoter(EbayAdapter):
    """Drives promote() with the two eBay calls stubbed out."""

    def __init__(self, first_error):
        self.auth = Auth("ebay_seller_a")
        self.settings = type("S", (), {"marketplace_id": "EBAY_GB"})()
        self._camp_dynamic = False
        self._first_error = first_error
        self.paths = []

    def _ensure_campaign(self):
        return "camp-1"

    def _campaign_is_dynamic(self, campaign_id):
        return False

    def _promote_call(self, path, body):
        self.paths.append(path)
        if "create_ads_by_inventory_reference" in path:
            return self._first_error
        return None                       # the by-listing-id call succeeds


NO_PROMOTABLE = (35061, "No promotable listings found for inventory reference "
                        "Id CL-7EL5CH with an inventory reference type of "
                        "INVENTORY_ITEM.")


def test_a_hand_made_listing_falls_back_to_its_listing_id():
    """eBay's wording contains 'found', not 'not found', so the old text match
    missed it and 29 of 75 listings failed with the fallback sitting there."""
    p = Promoter(NO_PROMOTABLE)
    p.promote("CL-7EL5CH", 2.0, listing_id="820000000001")
    assert any("bulk_create_ads_by_listing_id" in path for path in p.paths)


def test_an_internal_error_also_tries_the_listing_id():
    """A 500 from eBay is worth one cheap retry down the other path."""
    p = Promoter((2003, "Internal error"))
    p.promote("CL-93SCPX", 2.0, listing_id="820000000002")
    assert any("bulk_create_ads_by_listing_id" in path for path in p.paths)


def test_an_already_promoted_listing_is_not_re_promoted():
    """35036 means the ad exists — that path updates the bid, it must not go
    down the listing-id route."""
    p = Promoter((35036, "Ad already exists"))
    p._request = lambda *a, **k: None      # the bid-update call
    p.promote("CL-DONE", 2.0, listing_id="820000000003")
    assert not any("bulk_create_ads_by_listing_id" in path for path in p.paths)


def test_with_no_listing_id_the_error_is_raised_with_its_id():
    """Nothing left to try — and the errorId goes in the message, because
    that is what was missing when diagnosing this."""
    from app.platforms.ebay.adapter import EbayError

    p = Promoter(NO_PROMOTABLE)
    with pytest.raises(EbayError) as caught:
        p.promote("CL-NOID", 2.0, listing_id="")
    assert "35061" in str(caught.value)
