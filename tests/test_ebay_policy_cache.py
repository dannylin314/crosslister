"""Business policies belong to one account, not to the app.

A single shared cache file handed ebay-seller-b's policy IDs to ebay_seller_a; eBay
then refused the publish with "invalid data in the associated Fulfillment
policy", which reads like a broken policy rather than the wrong account's.
"""
import json

import pytest

from app import paths
from app.platforms.ebay.adapter import EbayAdapter, EbayError


class Auth:
    def __init__(self, account):
        self.account = account
        self.connected = True

    def access_token(self):
        return "token"


class Settings:
    marketplace_id = "EBAY_GB"
    fulfillment_policy_id = payment_policy_id = return_policy_id = ""


def adapter_for(account, responses=None):
    adapter = EbayAdapter.__new__(EbayAdapter)
    adapter.auth = Auth(account)
    adapter.settings = Settings()
    adapter._policies = None
    adapter._responses = responses or {}

    def _request(method, path, json_body=None):
        raise EbayError(adapter._responses.get(path, "boom"))
    adapter._request = _request
    return adapter


def test_each_account_gets_its_own_cache_file(data_dir):
    for account, policies in (("acct-a", {"fulfillment": "1"}),
                              ("acct-b", {"fulfillment": "2"})):
        (paths.data_dir() / f"ebay_policies_{account}.json").write_text(
            json.dumps(policies), encoding="utf-8")

    assert adapter_for("acct-a").get_policies() == {"fulfillment": "1"}
    assert adapter_for("acct-b").get_policies() == {"fulfillment": "2"}


def test_one_accounts_cache_is_never_served_to_another(data_dir):
    (paths.data_dir() / "ebay_policies_acct-a.json").write_text(
        json.dumps({"fulfillment": "1"}), encoding="utf-8")
    # acct-b has no cache, so it must go and ask — not borrow acct-a's.
    with pytest.raises(EbayError):
        adapter_for("acct-b").get_policies()


def test_an_account_without_business_policies_says_so(data_dir):
    adapter = adapter_for("no-policies", responses={
        "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_GB":
            'errorId":20403,"message":"Invalid'})
    with pytest.raises(EbayError) as caught:
        adapter.get_policies()
    message = str(caught.value)
    assert "not opted in to Business Policies" in message
    assert "no-policies" in message


def test_the_account_name_is_safe_in_a_filename(data_dir):
    # An account label goes into a path; anything odd is stripped.
    adapter = adapter_for("../../etc/passwd")
    with pytest.raises(EbayError):
        adapter.get_policies()
    assert not (paths.data_dir() / "..").joinpath("etc").exists()
