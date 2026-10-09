"""One developer keyset, several eBay seller accounts.

The app keys identify the application; the user token identifies the seller.
The token store used to hold a single token, so connecting a second account
silently replaced the first.
"""
import json

import httpx
import pytest

from app.platforms.ebay import auth as ebay_auth
from app.platforms.ebay.auth import (EbayAuth, default_account, forget_account,
                                     set_default_account, stored_accounts)
from tests.test_ebay import make_settings, token_response


def connect(label, transport):
    auth = EbayAuth(make_settings(), transport=transport)
    auth.exchange_code("code")
    auth.adopt_account(label)
    return auth


@pytest.fixture
def transport():
    return httpx.MockTransport(lambda request: token_response())


def test_two_accounts_both_keep_their_tokens(data_dir, transport):
    connect("seller-one", transport)
    connect("seller-two", transport)
    assert stored_accounts() == ["seller-one", "seller-two"]

    store = json.loads(ebay_auth.token_store_path().read_text())
    assert store["accounts"]["seller-one"]["refresh_token"] == "RT"
    assert store["accounts"]["seller-two"]["refresh_token"] == "RT"


def test_the_first_account_connected_becomes_the_default(data_dir, transport):
    connect("seller-one", transport)
    connect("seller-two", transport)
    assert default_account() == "seller-one"


def test_the_default_can_be_changed(data_dir, transport):
    connect("seller-one", transport)
    connect("seller-two", transport)
    assert set_default_account("seller-two")
    assert default_account() == "seller-two"
    assert stored_accounts()[0] == "seller-two"


def test_an_unknown_account_cannot_be_made_default(data_dir, transport):
    connect("seller-one", transport)
    assert set_default_account("nobody") is False
    assert default_account() == "seller-one"


def test_asking_for_one_account_gets_that_accounts_token(data_dir, transport):
    connect("seller-one", transport)
    connect("seller-two", transport)
    assert EbayAuth(make_settings(), account="seller-two").account == "seller-two"
    assert EbayAuth(make_settings()).account == "seller-one"   # the default


def test_forgetting_an_account_leaves_the_others(data_dir, transport):
    connect("seller-one", transport)
    connect("seller-two", transport)
    assert forget_account("seller-one")
    assert stored_accounts() == ["seller-two"]
    assert default_account() == "seller-two"


def test_an_old_single_token_file_still_works(data_dir):
    """The store used to be one flat token dict. It must keep working, and
    become an account rather than being thrown away."""
    ebay_auth.token_store_path().write_text(json.dumps({
        "refresh_token": "OLD", "access_token": "A", "access_token_expires_at": 0,
    }), encoding="utf-8")

    assert stored_accounts() == ["eBay account"]
    assert EbayAuth(make_settings()).refresh_token == "OLD"


def test_a_missing_store_is_simply_no_accounts(data_dir):
    assert stored_accounts() == []
    assert default_account() == ""
