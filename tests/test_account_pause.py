"""Pausing one Vinted account.

"Paused" has to mean the app doesn't touch that login at all — the scheduled
sweeps, the job queue and the buttons alike. A flag that only stopped the
scheduled import would be a promise the app didn't keep.
"""
import pytest

from app.accounts import add_account, all_accounts, is_paused, update_account


def pause(session, account_id):
    update_account(session, account_id, enabled=False)
    session.commit()


def test_is_paused_reads_the_flag(session):
    account = all_accounts(session)[0]
    assert is_paused(session, account.id) is False
    pause(session, account.id)
    assert is_paused(session, account.id) is True


def test_no_account_is_not_paused(session):
    assert is_paused(session, None) is False


def test_a_paused_account_is_out_of_the_scheduled_sweeps(session):
    from app.accounts import enabled_accounts

    account = all_accounts(session)[0]
    other = add_account(session, "still running")
    pause(session, account.id)

    running = [a.id for a in enabled_accounts(session)]
    assert account.id not in running
    assert other.id in running


def test_the_browser_refuses_to_open_for_a_paused_account(session):
    """Every Vinted action goes through _adapter, so one check covers the
    sweeps, the queue and the buttons."""
    from app.accounts import AccountRef
    from app.platforms.vinted.session import VintedPaused
    from app.routes import vinted as vr

    account = all_accounts(session)[0]
    pause(session, account.id)
    session.refresh(account)
    ref = AccountRef.of(account)

    with pytest.raises(VintedPaused) as caught:
        vr._adapter(ref)
    assert account.label in str(caught.value)
    assert "paused" in str(caught.value)


def test_you_can_still_open_a_paused_account_by_hand(session):
    """Pause stops the app acting on its own. It was never meant to lock you
    out of your own login - and a paused account is often exactly the one you
    need a window on, to log back in or to get a balance out."""
    from app.accounts import AccountRef
    from app.routes import vinted as vr

    account = all_accounts(session)[0]
    pause(session, account.id)
    session.refresh(account)
    ref = AccountRef.of(account)

    assert vr._adapter(ref, allow_paused=True) is not None


def test_the_open_and_login_buttons_work_on_a_paused_account(session, client):
    """Both buttons open a window for a human; neither lists or edits anything."""
    account = all_accounts(session)[0]
    pause(session, account.id)
    session.commit()

    for route in ("/vinted/open", "/vinted/login"):
        response = client.post(route, data={"account_id": account.id},
                               follow_redirects=False)
        assert response.status_code == 303, route
        assert "paused" not in response.headers["location"].lower(), route


def test_an_active_account_still_opens(session, monkeypatch):
    from app.accounts import AccountRef
    from app.routes import vinted as vr

    ref = AccountRef.of(all_accounts(session)[0])
    assert vr._adapter(ref) is not None


def test_a_paused_accounts_jobs_are_held_not_run(session):
    """Held, not failed: they run when the account comes back."""
    from app import jobs
    from app.models import Item, Job, generate_sku

    account = all_accounts(session)[0]
    other = add_account(session, "second")
    item = Item(sku=generate_sku(session), title="Thing")
    session.add(item)
    session.flush()
    session.add(Job(item_id=item.id, action="vinted-draft", status="queued",
                    account_id=account.id))
    session.add(Job(item_id=item.id, action="vinted-list", status="queued",
                    account_id=other.id))
    session.commit()
    pause(session, account.id)

    picked = jobs._next_queued()

    assert picked is not None, "the other account's job should still run"
    job_id, action = picked
    assert session.get(Job, job_id).account_id == other.id
    # and the paused one is still sitting there, untouched
    held = session.query(Job).filter(Job.account_id == account.id).one()
    assert held.status == "queued"


def test_everything_waits_when_the_only_account_is_paused(session):
    from app import jobs
    from app.models import Item, Job, generate_sku

    account = all_accounts(session)[0]
    item = Item(sku=generate_sku(session), title="Thing")
    session.add(item)
    session.flush()
    session.add(Job(item_id=item.id, action="vinted-draft", status="queued",
                    account_id=account.id))
    session.commit()
    pause(session, account.id)

    assert jobs._next_queued() is None


def test_auto_relist_skips_a_paused_accounts_items(session, monkeypatch):
    from app.models import Item, ItemStatus, Listing, ListingStatus, Photo, \
        Platform, generate_sku
    from app.routes import vinted as vr

    account = all_accounts(session)[0]
    item = Item(sku=generate_sku(session), title="Sold one, more in stock",
                status=ItemStatus.LISTED, quantity=2, needs_relist=True)
    session.add(item)
    session.flush()
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        account_id=account.id, platform_listing_id="V1",
                        status=ListingStatus.ENDED))
    session.commit()
    monkeypatch.setattr("app.config.load_yaml",
                        lambda: {"vinted": {"auto_relist": True}})

    pause(session, account.id)
    assert vr.auto_relist_pending() == 0, "a paused account must not be relisted on"


def test_the_page_offers_pause_and_resume(session, client):
    account = all_accounts(session)[0]

    page = client.get("/accounts").text
    assert f"/accounts/vinted/{account.id}/pause" in page
    assert "Pause account" in page

    client.post(f"/accounts/vinted/{account.id}/pause")
    page = client.get("/accounts").text
    assert "Resume account" in page
    assert "paused" in page

    client.post(f"/accounts/vinted/{account.id}/pause", data={"resume": "1"})
    assert "Pause account" in client.get("/accounts").text


def test_pausing_says_how_many_jobs_are_held(session, client):
    from app.models import Item, Job, generate_sku
    from urllib.parse import unquote

    account = all_accounts(session)[0]
    item = Item(sku=generate_sku(session), title="Thing")
    session.add(item)
    session.flush()
    for _ in range(3):
        session.add(Job(item_id=item.id, action="vinted-draft", status="queued",
                        account_id=account.id))
    session.commit()

    resp = client.post(f"/accounts/vinted/{account.id}/pause",
                       follow_redirects=False)

    message = unquote(resp.headers["location"])
    assert "3 queued job(s) are held, not cancelled" in message
