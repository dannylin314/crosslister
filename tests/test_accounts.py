"""Multiple Vinted accounts: separate browser sessions, per-account listings,
and an inventory that aggregates all of them."""
import pytest
from sqlalchemy import select

from app.accounts import (
    AccountError,
    AccountRef,
    account_id_for_item,
    add_account,
    all_accounts,
    default_account,
    remove_account,
    set_default,
    update_account,
)
from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Platform,
    VintedAccount,
)
from app.vinted_import import sync_wardrobe


def make_item(session, title="Nike hoodie grey", **kw):
    from app.models import generate_sku
    item = session.scalar(select(Item).where(Item.title == title))
    if item is None:
        item = Item(sku=generate_sku(session), title=title,
                    status=kw.pop("status", ItemStatus.LISTED), **kw)
        session.add(item)
        session.flush()
    return item


def live_listing(session, item, account, listing_id):
    listing = Listing(item_id=item.id, platform=Platform.VINTED,
                      account_id=account.id, platform_listing_id=listing_id,
                      url=f"https://www.vinted.co.uk/items/{listing_id}",
                      status=ListingStatus.ACTIVE)
    session.add(listing)
    session.flush()
    return listing


# ---------- bootstrap + management ----------

def test_bootstrap_creates_one_default_account(session):
    accounts = all_accounts(session)
    assert len(accounts) == 1
    assert accounts[0].is_default
    assert accounts[0].profile_dir  # its own browser profile


def test_added_account_gets_its_own_browser_profile(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second-account")
    assert second.profile_dir != first.profile_dir
    assert not second.is_default  # the first stays the default target


def test_duplicate_label_is_rejected(session):
    add_account(session, "Twin")
    with pytest.raises(AccountError):
        add_account(session, "twin")


def test_profile_url_accepts_a_bare_member_id(session):
    account = add_account(session, "By id", "12345678")
    assert account.profile_url == "https://www.vinted.co.uk/member/12345678"
    assert account.member_id == "12345678"


def test_two_accounts_cannot_share_a_profile_url(session):
    add_account(session, "One", "https://www.vinted.co.uk/member/111")
    with pytest.raises(AccountError):
        add_account(session, "Two", "https://www.vinted.co.uk/member/111")


def test_set_default_moves_the_flag(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    set_default(session, second.id)
    assert default_account(session).id == second.id
    assert not session.get(VintedAccount, first.id).is_default


def test_the_last_account_can_be_removed_and_is_not_reseeded(session):
    """Dropping the account you've finished with must actually leave you with
    none — the config.yaml seed must not resurrect it on the next start."""
    from app.accounts import bootstrap_accounts
    only = all_accounts(session)[0]
    remove_account(session, only.id)
    session.commit()
    assert all_accounts(session) == []

    bootstrap_accounts()          # what init_db() does on the next restart
    session.expire_all()
    assert all_accounts(session) == []


def test_removing_an_account_can_end_its_live_listings(session):
    """The inventory shouldn't keep claiming items are live on a login that's
    gone — but the items themselves stay."""
    only = all_accounts(session)[0]
    item = make_item(session, title="Was live on the old account")
    listing = live_listing(session, item, only, "444")

    remove_account(session, only.id, end_listings=True)
    session.flush()

    assert session.get(Listing, listing.id).status == ListingStatus.ENDED
    assert session.get(Item, item.id).status == ItemStatus.UNLISTED
    assert session.get(Item, item.id) is not None  # item + history kept


def test_ending_listings_leaves_an_item_still_live_on_ebay_alone(session):
    only = all_accounts(session)[0]
    item = make_item(session, title="Also on eBay")
    live_listing(session, item, only, "445")
    session.add(Listing(item_id=item.id, platform=Platform.EBAY,
                        platform_listing_id="E9", status=ListingStatus.ACTIVE))
    session.flush()

    remove_account(session, only.id, end_listings=True)
    session.flush()

    assert session.get(Item, item.id).status == ItemStatus.LISTED


def test_removing_an_account_keeps_its_items(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item = make_item(session)
    live_listing(session, item, second, "555")

    remove_account(session, second.id)
    session.flush()
    listing = session.scalar(select(Listing).where(
        Listing.platform_listing_id == "555"))
    assert listing is not None          # item history survives
    assert listing.account_id is None   # it just loses the account tag
    assert default_account(session).id == first.id


def test_removing_the_default_promotes_another(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    set_default(session, second.id)
    remove_account(session, second.id)
    assert default_account(session).id == first.id


def test_disabled_account_is_skipped_by_sweeps(session):
    from app.accounts import enabled_accounts
    second = add_account(session, "paused one")
    update_account(session, second.id, enabled=False)
    assert second.id not in [a.id for a in enabled_accounts(session)]


# ---------- listings belong to an account ----------

def test_item_actions_go_back_to_the_account_it_was_listed_on(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item = make_item(session)
    listing = live_listing(session, item, second, "900")
    session.refresh(item)
    assert account_id_for_item(session, item) == second.id

    # after it ends, a relist still targets that same account, not the default
    listing.status = ListingStatus.ENDED
    session.flush()
    session.refresh(item)
    assert account_id_for_item(session, item) == second.id
    assert default_account(session).id == first.id


def test_item_with_no_vinted_history_uses_the_default(session):
    add_account(session, "second")
    item = make_item(session)
    session.refresh(item)
    assert account_id_for_item(session, item) == default_account(session).id


def test_inventory_aggregates_live_items_from_every_account(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    a = make_item(session, title="Item on first")
    b = make_item(session, title="Item on second")
    live_listing(session, a, first, "1")
    live_listing(session, b, second, "2")
    session.refresh(a)
    session.refresh(b)

    live = session.scalars(select(Listing).where(
        Listing.status == ListingStatus.ACTIVE)).all()
    assert {l.account_id for l in live} == {first.id, second.id}
    assert [acc.label for acc in a.vinted_accounts] == [first.label]
    assert [acc.label for acc in b.vinted_accounts] == [second.label]


# ---------- the safety-critical bit: imports stay in their own lane ----------

RAW = [{
    "id": "111", "title": "Nike hoodie grey", "price": "£25.00",
    "url": "https://www.vinted.co.uk/items/111", "img": "",
    "details": {"title": "Nike hoodie grey", "price": "£25.00"},
}]


def test_import_tags_new_listings_with_the_importing_account(session):
    second = add_account(session, "second")
    sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"", account_id=second.id)
    listing = session.scalar(select(Listing).where(
        Listing.platform_listing_id == "111"))
    assert listing.account_id == second.id


def test_importing_one_wardrobe_never_ends_another_accounts_listings(session):
    """The reconcile that ends listings missing from a scrape must only look at
    the scraped account — otherwise account B's import would delist account A."""
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item = make_item(session, title="Only on first")
    other = live_listing(session, item, first, "777")

    # account B's wardrobe has one unrelated item and no sign of listing 777
    stats = sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"",
                          account_id=second.id)

    assert stats["removed"] == 0
    assert session.get(Listing, other.id).status == ListingStatus.ACTIVE
    assert session.get(Item, item.id).status == ItemStatus.LISTED


def test_import_still_ends_listings_missing_from_its_own_wardrobe(session):
    second = add_account(session, "second")
    item = make_item(session, title="Was on second")
    gone = live_listing(session, item, second, "888")

    # missing from two scrapes: the first absence is only noted, because a
    # restricted account hides its listings and they come back
    first = sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"",
                          account_id=second.id)
    assert first["removed"] == 0
    stats = sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"",
                          account_id=second.id)

    assert stats["removed"] == 1
    assert session.get(Listing, gone.id).status == ListingStatus.ENDED
    assert session.get(Item, item.id).status == ItemStatus.UNLISTED


def test_item_live_on_two_accounts_stays_listed_when_one_ends(session):
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item = make_item(session, title="Up on both")
    live_listing(session, item, first, "300")
    kept = live_listing(session, item, second, "301")

    # first account's wardrobe no longer shows 300
    sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"", account_id=first.id)

    assert session.get(Listing, kept.id).status == ListingStatus.ACTIVE
    assert session.get(Item, item.id).status == ItemStatus.LISTED  # still live elsewhere


def test_a_draft_saved_on_one_account_is_not_claimed_by_another(session):
    """A published listing links to the draft it came from — but only a draft
    saved on the SAME login."""
    first = all_accounts(session)[0]
    second = add_account(session, "second")
    item = make_item(session, title="Nike hoodie grey", status=ItemStatus.DRAFT)
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=first.id, platform_listing_id="",
                        status=ListingStatus.DRAFT))
    session.flush()

    sync_wardrobe(session, RAW, fetch_bytes=lambda url: b"", account_id=second.id)

    draft = session.scalar(select(Listing).where(
        Listing.status == ListingStatus.DRAFT))
    assert draft.platform_listing_id == ""  # untouched by the other account
    imported = session.scalar(select(Listing).where(
        Listing.platform_listing_id == "111"))
    assert imported.account_id == second.id


def test_account_ref_is_a_detached_snapshot(session):
    account = all_accounts(session)[0]
    ref = AccountRef.of(account)
    assert (ref.id, ref.label, ref.profile_dir) == (
        account.id, account.label, account.profile_dir)


def test_a_published_draft_links_even_when_live_on_another_account(session):
    """An item live on account A can have its account-B draft published — that
    is the point of two accounts. Skipping those made the import create a
    second, thin copy of the item (blob title, no photos, £0) instead of
    linking the listing to the item it came from."""
    from app.models import Photo

    first = all_accounts(session)[0]
    second = add_account(session, "second shop")
    item = make_item(session, title="Under Armour Navy Training Shorts Small")
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    live_listing(session, item, first, "111111")          # live on account A
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=second.id, platform_listing_id="",
                        status=ListingStatus.DRAFT))       # drafted on account B
    session.commit()
    before = session.query(Item).count()

    # account B's wardrobe now shows the published draft
    sync_wardrobe(session, [{
        "id": "222222", "title": "Under Armour Navy Training Shorts Small",
        "price": "25.00", "url": "https://www.vinted.co.uk/items/222222", "img": "",
        "details": {"title": "Under Armour Navy Training Shorts Small",
                    "price": "25.00"},
    }], fetch_bytes=lambda url: b"", account_id=second.id)

    assert session.query(Item).count() == before, "a duplicate item was created"
    session.refresh(item)
    ids = {(l.platform_listing_id, l.status.value, l.account_id)
           for l in item.listings}
    assert ("222222", "active", second.id) in ids, ids
    assert ("", "draft", second.id) not in ids, "the draft marker should be consumed"


def test_a_draft_is_not_linked_when_already_live_on_that_same_account(session):
    """The original guard still stands for the account that matters."""
    from app.models import Photo

    account = all_accounts(session)[0]
    item = make_item(session, title="Nike Tech Fleece Hoodie Grey")
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    live_listing(session, item, account, "333333")
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=account.id, platform_listing_id="",
                        status=ListingStatus.DRAFT))
    session.commit()
    before = session.query(Item).count()

    sync_wardrobe(session, [{
        "id": "333333", "title": "Nike Tech Fleece Hoodie Grey", "price": "25.00",
        "url": "u", "img": "",
        "details": {"title": "Nike Tech Fleece Hoodie Grey", "price": "25.00"},
    }, {
        "id": "444444", "title": "Nike Tech Fleece Hoodie Grey", "price": "25.00",
        "url": "u2", "img": "",
        "details": {"title": "Nike Tech Fleece Hoodie Grey", "price": "25.00"},
    }], fetch_bytes=lambda url: b"", account_id=account.id)

    session.refresh(item)
    # 444444 is a genuinely separate listing on the same account, not the draft
    assert session.query(Item).count() == before + 1
