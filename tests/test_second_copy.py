"""Listing an item that's already on Vinted.

Two separate cases were both refused with "already listed on Vinted":
  - a SECOND ACCOUNT, which is the entire point of having more than one, and
  - a second copy on the same account, which is the seller's call (two of the
    same garment; Vinted may or may not read it as a duplicate).
"""
import pytest

FORM = {"title": "Nike Hoodie Grey", "description": "", "brand": "Nike",
        "category": "hoodies", "size": "M", "colour": "Grey", "condition": "good",
        "price": "25.00", "quantity": "2"}


def live_item(client, session, account_id=1, listing_id="V1"):
    from app.models import Listing, ListingStatus, Photo, Platform
    resp = client.post("/items", data=FORM, follow_redirects=False)
    item_id = int(resp.headers["location"].rsplit("/", 1)[1])
    session.add(Photo(item_id=item_id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item_id, platform=Platform.VINTED,
                        account_id=account_id, platform_listing_id=listing_id,
                        status=ListingStatus.ACTIVE))
    session.commit()
    return item_id


def second_account(session):
    from app.accounts import add_account
    account = add_account(session, "second shop")
    session.commit()
    return account.id


# ---------- a different account is simply allowed ----------

def test_drafting_on_a_second_account_is_not_a_clash(session, client, monkeypatch):
    from app.accounts import AccountRef, all_accounts
    from app.routes import vinted as vr

    other_id = second_account(session)
    item_id = live_item(client, session, account_id=1)
    other = AccountRef.of([a for a in all_accounts(session) if a.id == other_id][0])

    saved = []

    class Adapter:
        def save_draft(self, item, with_price=False):
            saved.append(item.sku)

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    monkeypatch.setattr(vr, "_live_listing_we_thought_was_gone",
                        lambda item, aid: None)
    result = vr._vinted_draft_core(item_id, other)

    assert "✓" in result, result
    assert saved, "being live on another account must not block this one"


def test_publishing_to_a_second_account_is_allowed(session, client):
    other_id = second_account(session)
    item_id = live_item(client, session, account_id=1)

    resp = client.post(f"/items/{item_id}/publish/vinted",
                       data={"account_id": other_id}, follow_redirects=False)

    assert "error=" not in resp.headers["location"], resp.headers["location"]


# ---------- the same account needs an explicit yes ----------

def test_the_same_account_is_refused_by_default(session, client, monkeypatch):
    from app.routes import vinted as vr

    item_id = live_item(client, session, account_id=1, listing_id="V5")

    def must_not_run(account=None):
        raise AssertionError("must not open a browser for a refused draft")

    monkeypatch.setattr(vr, "_adapter", must_not_run)
    result = vr._vinted_draft_core(item_id, None)

    assert "already live" in result
    assert "list it anyway" in result, "must say how to override it"


def test_forcing_it_posts_a_second_copy(session, client, monkeypatch):
    from app.routes import vinted as vr

    item_id = live_item(client, session, account_id=1, listing_id="V6")
    saved = []

    class Adapter:
        def save_draft(self, item, with_price=False):
            saved.append(item.sku)

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_draft_core(item_id, None, force=True)

    assert "✓" in result, result
    assert saved


def test_the_route_refuses_without_the_tick_and_says_why(session, client):
    from urllib.parse import unquote

    item_id = live_item(client, session, account_id=1, listing_id="V7")
    resp = client.post(f"/items/{item_id}/publish/vinted", data={"account_id": 1},
                       follow_redirects=False)

    location = unquote(resp.headers["location"])
    assert "Already listed" in location and "list it anyway" in location


def test_the_route_goes_ahead_when_ticked(session, client):
    item_id = live_item(client, session, account_id=1, listing_id="V8")
    resp = client.post(f"/items/{item_id}/publish/vinted",
                       data={"account_id": 1, "force": "1"}, follow_redirects=False)

    assert "error=" not in resp.headers["location"]


# ---------- the page offers it ----------

def test_the_item_page_offers_every_account_and_the_override(session, client):
    second_account(session)
    item_id = live_item(client, session, account_id=1, listing_id="V9")

    page = client.get(f"/items/{item_id}").text

    assert "already live here" in page, "the picker must flag the live account"
    assert 'name="force"' in page, "and offer the override"
    assert "second shop" in page


def test_a_sold_item_still_offers_nothing(session, client):
    from app.models import Item

    item_id = live_item(client, session, listing_id="V10")
    item = session.get(Item, item_id)
    item.status = __import__("app.models", fromlist=["ItemStatus"]).ItemStatus.SOLD
    session.commit()

    page = client.get(f"/items/{item_id}").text
    assert "Publish to Vinted" not in page
