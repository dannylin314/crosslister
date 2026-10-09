"""A draft must never be saved on top of a listing that's still live.

That combination — live listing plus a draft of the same item — is a duplicate
you have to go and delete by hand on Vinted. It happened once because our record
said "ended" while the delete hadn't actually taken.
"""
import pytest

from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Photo,
    Platform,
    generate_sku,
)
from app.vinted_import import listing_gone_http

LIVE_PAGE = (200, "Nike hoodie grey £25.00 Buy now" + "x" * 200_000)
NOT_FOUND = (200, "Page not found\nCheck the link is correct, or browse the catalogue")
HARD_404 = (404, "")
THROTTLED = (429, "You are rate limited")


@pytest.mark.parametrize("response,expected", [
    (HARD_404, True),
    ((410, ""), True),
    (NOT_FOUND, True),
    (LIVE_PAGE, False),
    (THROTTLED, None),
    ((503, ""), None),
    ((200, "Access denied. Please verify."), None),
    ((200, "short body"), None),          # truncated page proves nothing
])
def test_listing_gone_verdicts(response, expected):
    assert listing_gone_http("u", fetch=lambda url: response) is expected


def test_a_network_error_is_not_a_verdict():
    def boom(url):
        raise OSError("connection reset")
    assert listing_gone_http("u", fetch=boom) is None


def _item_with_ended_listing(session, listing_id="777", account_id=None):
    item = Item(sku=generate_sku(session), title="Carhartt shorts",
                status=ItemStatus.DELISTED)
    session.add(item)
    session.flush()
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=account_id, platform_listing_id=listing_id,
                        url=f"https://www.vinted.co.uk/items/{listing_id}",
                        status=ListingStatus.ENDED))
    session.commit()
    return item


def test_draft_is_skipped_when_the_listing_is_still_live(session, data_dir,
                                                         monkeypatch):
    from app import vinted_import
    from app.routes import vinted as vr

    item = _item_with_ended_listing(session, account_id=1)
    item_id = item.id
    monkeypatch.setattr(vinted_import, "listing_gone_http",
                        lambda url, fetch=None: False)   # Vinted: still up

    def must_not_run(account=None):
        raise AssertionError("must not open the upload form for a live listing")

    monkeypatch.setattr(vr, "_adapter", must_not_run)
    result = vr._vinted_draft_core(item_id, None)

    assert "still live" in result and "no duplicate" in result
    session.expire_all()
    fresh = session.get(Item, item_id)
    # our record was wrong — Vinted wins, and the listing goes back to live
    assert fresh.listings[0].status == ListingStatus.ACTIVE
    assert fresh.status == ItemStatus.LISTED


def test_draft_proceeds_when_the_listing_is_confirmed_gone(session, data_dir,
                                                           monkeypatch):
    from app import vinted_import
    from app.routes import vinted as vr

    item = _item_with_ended_listing(session, listing_id="778", account_id=1)
    item_id = item.id
    monkeypatch.setattr(vinted_import, "listing_gone_http",
                        lambda url, fetch=None: True)

    saved = []

    class Adapter:
        def save_draft(self, fresh_item, with_price=False):
            saved.append(fresh_item.sku)

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    result = vr._vinted_draft_core(item_id, None)

    assert "✓" in result and saved


def test_a_throttled_check_does_not_stall_the_draft(session, data_dir, monkeypatch):
    """Vinted throttles often; refusing every draft during a 429 would jam the
    queue for something we have no evidence about."""
    from app import vinted_import
    from app.routes import vinted as vr

    item = _item_with_ended_listing(session, listing_id="779", account_id=1)
    item_id = item.id
    monkeypatch.setattr(vinted_import, "listing_gone_http",
                        lambda url, fetch=None: None)

    saved = []

    class Adapter:
        def save_draft(self, fresh_item, with_price=False):
            saved.append(fresh_item.sku)

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    assert "✓" in vr._vinted_draft_core(item_id, None)
    assert saved


def test_a_listing_live_on_another_account_does_not_block(session, data_dir,
                                                          monkeypatch):
    """Listing the same item on a second account is deliberate, not a duplicate."""
    from app.accounts import add_account
    from app import vinted_import
    from app.routes import vinted as vr

    second = add_account(session, "second account")
    session.commit()
    item = _item_with_ended_listing(session, listing_id="780", account_id=second.id)
    item_id = item.id

    checked = []

    def spy(url, fetch=None):
        checked.append(url)
        return False

    monkeypatch.setattr(vinted_import, "listing_gone_http", spy)

    saved = []

    class Adapter:
        def save_draft(self, fresh_item, with_price=False):
            saved.append(fresh_item.sku)

    monkeypatch.setattr(vr, "_adapter", lambda account=None: Adapter())
    from app.accounts import AccountRef, all_accounts
    first = AccountRef.of(all_accounts(session)[0])

    assert "✓" in vr._vinted_draft_core(item_id, first)
    assert saved, "drafting on a different account must not be blocked"
    assert not checked, "the other account's listing isn't even relevant"
