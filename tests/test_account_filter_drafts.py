"""Filtering the inventory by Vinted account includes that account's drafts.

A drafted item is on that account — it's work waiting there, and it's exactly
what you want to see when you filter to that login to finish publishing.
"""
from app.accounts import add_account, all_accounts
from app.models import Item, ItemStatus, Listing, ListingStatus, Platform


def item_with(session, title, account_id, status):
    item = Item(sku=f"CL-{title[:6].upper().replace(' ', '')}", title=title,
                status=ItemStatus.UNLISTED)
    session.add(item)
    session.flush()
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=account_id, platform_listing_id="",
                        status=status))
    session.flush()
    return item


def test_a_drafted_item_shows_under_its_account(session, client):
    account = all_accounts(session)[0]
    item_with(session, "Drafted here", account.id, ListingStatus.DRAFT)
    session.commit()

    page = client.get(f"/?account={account.id}").text
    assert "Drafted here" in page


def test_a_live_item_still_shows_under_its_account(session, client):
    account = all_accounts(session)[0]
    item_with(session, "Live here", account.id, ListingStatus.ACTIVE)
    session.commit()

    assert "Live here" in client.get(f"/?account={account.id}").text


def test_another_accounts_draft_is_not_shown(session, client):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item_with(session, "Drafted elsewhere", second.id, ListingStatus.DRAFT)
    session.commit()

    assert "Drafted elsewhere" not in client.get(f"/?account={first.id}").text
    assert "Drafted elsewhere" in client.get(f"/?account={second.id}").text


def test_no_account_means_on_no_vinted_account_at_all(session, client):
    """A draft counts as being on an account, so it isn't 'none'."""
    account = all_accounts(session)[0]
    item_with(session, "Drafted somewhere", account.id, ListingStatus.DRAFT)
    loose = Item(sku="CL-LOOSE9", title="On nothing", status=ItemStatus.UNLISTED)
    session.add(loose)
    session.commit()

    page = client.get("/?account=none").text
    assert "On nothing" in page
    assert "Drafted somewhere" not in page


def test_an_ended_listing_does_not_count_as_being_on_the_account(session, client):
    account = all_accounts(session)[0]
    item_with(session, "Ended there", account.id, ListingStatus.ENDED)
    session.commit()

    assert "Ended there" not in client.get(f"/?account={account.id}").text
