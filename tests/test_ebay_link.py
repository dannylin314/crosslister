"""Recording an eBay listing you created by hand.

The app can't always publish for you — eBay restricts listing after a policy
action, quotas run out — so a manual listing still has to be trackable, or the
inventory quietly disagrees with reality and nothing cross-delists.
"""
import pytest

from app.routes.ebay import parse_ebay_listing_id

FORM = {
    "title": "The North Face Womens Jacket", "description": "", "brand": "TNF",
    "category": "jackets", "size": "M", "colour": "Black", "condition": "good",
    "price": "45.00", "quantity": "1",
}


def make_item(client, **overrides):
    resp = client.post("/items", data={**FORM, **overrides}, follow_redirects=False)
    return int(resp.headers["location"].rsplit("/", 1)[1])


@pytest.mark.parametrize("pasted,expected", [
    ("https://www.ebay.co.uk/itm/123456789012", "123456789012"),
    ("https://www.ebay.co.uk/itm/North-Face-Jacket/226789012345?hash=item3d", "226789012345"),
    ("https://www.ebay.com/itm/226789012345", "226789012345"),
    ("https://www.ebay.co.uk/sh/lst/active?item=123456789012", "123456789012"),
    ("  123456789012  ", "123456789012"),
])
def test_every_shape_of_link_is_understood(pasted, expected):
    assert parse_ebay_listing_id(pasted) == expected


@pytest.mark.parametrize("junk", ["", "nonsense", "ebay.co.uk/itm/12345", "12345"])
def test_junk_is_rejected_rather_than_guessed(junk):
    assert parse_ebay_listing_id(junk) == ""


def test_recording_a_listing_makes_the_item_listed(client, session):
    from app.models import Item, ListingStatus, Platform

    item_id = make_item(client)
    resp = client.post(f"/items/{item_id}/ebay/link",
                       data={"url": "https://www.ebay.co.uk/itm/123456789012"},
                       follow_redirects=False)

    assert resp.status_code == 303
    from urllib.parse import unquote
    assert "recorded" in unquote(resp.headers["location"])
    item = session.get(Item, item_id)
    session.refresh(item)
    listing = item.active_listing(Platform.EBAY)
    assert listing is not None
    assert listing.platform_listing_id == "123456789012"
    assert listing.url == "https://www.ebay.co.uk/itm/123456789012"
    assert listing.status == ListingStatus.ACTIVE
    assert item.status.value == "listed"


def test_a_bad_paste_changes_nothing(client, session):
    from app.models import Item, Platform

    item_id = make_item(client)
    resp = client.post(f"/items/{item_id}/ebay/link", data={"url": "my listing"},
                       follow_redirects=False)

    assert "error=" in resp.headers["location"]
    item = session.get(Item, item_id)
    session.refresh(item)
    assert item.active_listing(Platform.EBAY) is None


def test_the_same_listing_cannot_be_recorded_against_two_items(client, session):
    from app.models import Item, Platform

    first = make_item(client)
    second = make_item(client, title="A different jacket")
    client.post(f"/items/{first}/ebay/link", data={"url": "123456789012"})

    resp = client.post(f"/items/{second}/ebay/link", data={"url": "123456789012"},
                       follow_redirects=False)

    from urllib.parse import unquote
    assert "already recorded" in unquote(resp.headers["location"])
    other = session.get(Item, second)
    session.refresh(other)
    assert other.active_listing(Platform.EBAY) is None


def test_re_recording_the_same_listing_revives_it(client, session):
    """An ended listing you relisted by hand under the same number comes back."""
    from app.models import Item, ListingStatus, Platform

    item_id = make_item(client)
    client.post(f"/items/{item_id}/ebay/link", data={"url": "123456789012"})
    item = session.get(Item, item_id)
    session.refresh(item)
    listing = item.active_listing(Platform.EBAY)
    listing.status = ListingStatus.ENDED
    session.commit()

    client.post(f"/items/{item_id}/ebay/link", data={"url": "123456789012"})

    session.refresh(item)
    assert item.active_listing(Platform.EBAY) is not None
    assert len([l for l in item.listings if l.platform == Platform.EBAY]) == 1


def test_a_manually_recorded_listing_cross_delists_from_a_vinted_sale(client, session):
    """The point of recording it: a Vinted sale must still end the eBay side."""
    from app.models import Item, Listing, ListingStatus, Platform
    from app.sales import process_sale

    item_id = make_item(client)
    client.post(f"/items/{item_id}/ebay/link", data={"url": "123456789012"})
    item = session.get(Item, item_id)
    session.refresh(item)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="V9", status=ListingStatus.ACTIVE))
    session.commit()

    ended = []
    process_sale(session, Platform.VINTED, "V9",
                 ebay_delist=lambda ref, account='': ended.append(ref.listing_id))

    assert ended == ["123456789012"], "the hand-made eBay listing wasn't ended"


def test_the_form_shows_only_when_nothing_is_live_on_ebay(client):
    item_id = make_item(client)
    assert f"/items/{item_id}/ebay/link" in client.get(f"/items/{item_id}").text

    client.post(f"/items/{item_id}/ebay/link", data={"url": "123456789012"})
    assert f"/items/{item_id}/ebay/link" not in client.get(f"/items/{item_id}").text


# ---------- listings that live on a different eBay account ----------

class OtherAccountAdapter:
    """The app is connected to one account; the listing is on another."""
    class auth:
        connected = True

    def connected_user_id(self):
        return "ebay-seller-b"

    def listing_owner(self, listing_id):
        return {"seller": "ebay_seller_a", "status": "Active", "title": "Perfume"}


def test_a_listing_on_another_account_is_recorded_as_such(client, session,
                                                          monkeypatch):
    """The bug this fixes: a hand-made listing on a second eBay account is
    invisible to the connected account's active list, so the nightly reconcile
    decided it had ended — minutes after it was recorded."""
    from app.models import Item, Platform
    from app.routes import ebay as eb
    from urllib.parse import unquote

    monkeypatch.setattr(eb, "get_adapter", lambda: OtherAccountAdapter())
    item_id = make_item(client)

    resp = client.post(f"/items/{item_id}/ebay/link", data={"url": "820051140135"},
                       follow_redirects=False)

    assert "ebay_seller_a" in unquote(resp.headers["location"]), "must say whose it is"
    item = session.get(Item, item_id)
    session.refresh(item)
    listing = item.active_listing(Platform.EBAY)
    assert listing.seller_account == "ebay_seller_a"


def test_the_reconcile_leaves_another_accounts_listing_alone(session, monkeypatch):
    from app.models import Item, Listing, ListingStatus, Platform, generate_sku
    from app import scheduler

    item = Item(sku=generate_sku(session), title="On the other account",
                status=__import__("app.models", fromlist=["ItemStatus"]).ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="820051140135",
                        seller_account="ebay_seller_a", status=ListingStatus.ACTIVE))
    mine = Listing(item_id=item.id, platform=Platform.EBAY,
                   platform_listing_id="287431962030", status=ListingStatus.ACTIVE)
    session.add(mine)
    session.commit()

    class Adapter:
        class auth:
            connected = True

        def active_listing_ids(self):
            return {"287431962030"}          # only the connected account's

        def published_listing_id(self, offer_id):
            return None

    scheduler.reconcile_ebay_listings(Adapter())

    session.expire_all()
    rows = {l.platform_listing_id: l.status for l in session.query(Listing).all()}
    assert rows["820051140135"] == ListingStatus.ACTIVE,         "a listing on another account must not be ended by our sweep"
    assert rows["287431962030"] == ListingStatus.ACTIVE


def test_a_sale_asks_you_to_end_the_other_accounts_listing_by_hand(session,
                                                                  monkeypatch):
    """The app can't call the API for a listing it doesn't own — it has to say so
    rather than fail silently or pretend it ended it."""
    from app.models import Item, ItemStatus, Listing, ListingStatus, Platform, generate_sku
    from app.sales import process_sale

    item = Item(sku=generate_sku(session), title="Cross-listed", quantity=1,
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="820051140135",
                        seller_account="ebay_seller_a", status=ListingStatus.ACTIVE))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="V1", status=ListingStatus.ACTIVE))
    session.commit()

    from app.platforms.ebay import auth as ebay_auth

    called = []
    sent = []

    class Notifier:
        def send(self, msg):
            sent.append(msg)

    # an account the app has no token for: it can only ask
    monkeypatch.setattr(ebay_auth, "stored_accounts", lambda: ["ebay-seller-b"])
    process_sale(session, Platform.VINTED, "V1", notifier=Notifier(),
                 ebay_delist=lambda ref, account='': called.append(ref.listing_id))

    assert called == [], "must not call the API for someone else's listing"
    assert any("ebay_seller_a" in m and "by hand" in m for m in sent), sent


def test_a_sale_ends_the_other_accounts_listing_once_it_is_connected(session,
                                                                     monkeypatch):
    """Same stock listed on two eBay accounts for exposure: selling it once
    has to take the other listing down, or it sells twice."""
    from sqlalchemy import select

    from app.models import Item, Listing, ListingStatus, Platform
    from app.platforms.ebay import auth as ebay_auth
    from app.sales import process_sale

    item = Item(sku="CL-BOTH", title="On both accounts", quantity=1)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="820051140135",
                        seller_account="ebay_seller_a", status=ListingStatus.ACTIVE))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="V2", status=ListingStatus.ACTIVE))
    session.commit()

    acted_as = []
    monkeypatch.setattr(ebay_auth, "stored_accounts",
                        lambda: ["ebay-seller-b", "ebay_seller_a"])
    process_sale(session, Platform.VINTED, "V2",
                 ebay_delist=lambda ref, account='': acted_as.append(
                     (ref.listing_id, account)))

    assert acted_as == [("820051140135", "ebay_seller_a")], acted_as
    ebay = session.scalar(select(Listing).where(
        Listing.platform_listing_id == "820051140135"))
    assert ebay.status == ListingStatus.ENDED
