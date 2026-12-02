"""Managing several eBay seller accounts from the accounts page."""
import json

import httpx
import pytest

from app.platforms.ebay import auth as ebay_auth
from tests.test_ebay import make_settings, token_response


def connect(label):
    auth = ebay_auth.EbayAuth(make_settings(),
                              transport=httpx.MockTransport(lambda r: token_response()))
    auth.exchange_code("code")
    auth.adopt_account(label)


def test_the_page_lists_every_connected_account(session, client, data_dir, monkeypatch):
    # The account list only renders when eBay credentials are configured; set
    # them here so the test doesn't depend on a developer's local .env.
    for key in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "EBAY_REDIRECT_URI"):
        monkeypatch.setenv(key, "test")
    connect("seller-one")
    connect("seller-two")
    page = client.get("/accounts").text
    assert "seller-one" in page and "seller-two" in page
    assert "default" in page


def test_the_page_is_fine_with_no_ebay_accounts(session, client, data_dir):
    assert client.get("/accounts").status_code == 200


def test_the_default_can_be_switched_from_the_page(session, client, data_dir):
    connect("seller-one")
    connect("seller-two")
    response = client.post("/ebay/accounts/default", data={"account": "seller-two"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert ebay_auth.default_account() == "seller-two"


def test_switching_to_an_unknown_account_is_refused(session, client, data_dir):
    connect("seller-one")
    response = client.post("/ebay/accounts/default", data={"account": "ghost"},
                           follow_redirects=False)
    assert "error=" in response.headers["location"]
    assert ebay_auth.default_account() == "seller-one"


def test_signing_out_drops_only_that_account(session, client, data_dir):
    connect("seller-one")
    connect("seller-two")
    client.post("/ebay/accounts/forget", data={"account": "seller-one"},
                follow_redirects=False)
    assert ebay_auth.stored_accounts() == ["seller-two"]


def test_signing_out_leaves_the_listings_alone(session, client, data_dir):
    """The listing still exists on eBay; forgetting a token isn't delisting."""
    from app.models import Item, Listing, ListingStatus, Platform

    connect("seller-one")
    item = Item(sku="CL-EB1", title="A tee")
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="E1", seller_account="seller-one",
                        status=ListingStatus.ACTIVE))
    session.commit()

    client.post("/ebay/accounts/forget", data={"account": "seller-one"},
                follow_redirects=False)
    listing = session.scalars(session.query(Listing).statement).first()
    assert listing.status == ListingStatus.ACTIVE
    assert listing.seller_account == "seller-one"
