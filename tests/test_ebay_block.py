"""An eBay account-level listing restriction must stop a run, not be retried
item by item — firing dozens more rejected listing attempts at an account eBay
has just actioned is the worst possible response to it."""
import json

import pytest

from app.platforms.ebay.adapter import (
    EbayError,
    EbayListingBlocked,
    listing_block_message,
)

RESTRICTION = (
    "eBay has restricted your ability to list new items for 10 days as a "
    "result of not following eBay policy. You can still access other features "
    "on eBay.<br />\n<br />\nFor more information about this, please check "
    "your messages in My eBay."
    '<font color="#757575" size="1">{e297020-1259406x}</font>'
)
BLOCKED_BODY = json.dumps({"errors": [{
    "errorId": 25019, "domain": "API_INVENTORY", "category": "Request",
    "message": "Cannot revise listing. The item cannot be listed or modified.",
    "parameters": [{"name": "0", "value": RESTRICTION}]}]})


def test_the_restriction_is_recognised_and_read_out_of_the_error():
    msg = listing_block_message(BLOCKED_BODY)
    assert "restricted your ability to list new items for 10 days" in msg
    assert "<" not in msg and "{e297020" not in msg  # markup and trace id stripped


def test_a_truncated_body_still_yields_the_sentence():
    msg = listing_block_message(BLOCKED_BODY[:420])
    assert "restricted your ability to list" in msg


def test_a_trading_api_xml_restriction_is_recognised():
    msg = listing_block_message(
        "<Errors><LongMessage>eBay has suspended your ability to list new "
        "items.</LongMessage></Errors>")
    assert "suspended your ability to list" in msg


@pytest.mark.parametrize("body", [
    "",
    '{"errors":[{"errorId":25002,"message":"A user error has occurred."}]}',
    '{"errors":[{"errorId":25019,"message":"The title may contain improper words."}]}',
    "<html>502 Bad Gateway</html>",
])
def test_ordinary_errors_are_not_treated_as_an_account_block(body):
    assert listing_block_message(body) == ""


def test_request_raises_the_blocked_error_not_a_generic_one(monkeypatch, data_dir):
    """A 400 carrying the restriction must come back as EbayListingBlocked so
    callers can stop the whole run."""
    from app.config import EbaySettings
    from app.platforms.ebay import adapter as mod

    class FakeResponse:
        status_code = 400
        text = BLOCKED_BODY

    class FakeClient:
        def request(self, *a, **kw):
            return FakeResponse()

    class FakeAuth:
        def access_token(self):
            return "tok"

    ebay = mod.EbayAdapter.__new__(mod.EbayAdapter)
    ebay._client = FakeClient()
    ebay.auth = FakeAuth()
    ebay.api_base = "https://api.ebay.com"
    ebay.settings = EbaySettings(client_id="x", client_secret="y", redirect_uri="z")

    with pytest.raises(EbayListingBlocked) as caught:
        ebay._request("POST", "/sell/inventory/v1/offer/123/publish")
    assert "10 days" in str(caught.value)
    assert isinstance(caught.value, EbayError)  # existing handlers still catch it


def test_queued_ebay_jobs_are_held_instead_of_hammering(session, monkeypatch):
    """One blocked publish holds the rest of the queue — the 15 back-to-back
    rejections that prompted this must not happen again."""
    from app import jobs
    from app.models import Item, Job, generate_sku

    sent = []
    monkeypatch.setattr(jobs, "get_notifier",
                        lambda: type("N", (), {"send": lambda _s, m: sent.append(m)})())

    item = Item(sku=generate_sku(session), title="Thing")
    session.add(item)
    session.flush()
    for _ in range(5):
        session.add(Job(item_id=item.id, action="ebay-list", status="queued"))
    session.add(Job(item_id=item.id, action="vinted-draft", status="queued"))
    session.commit()

    jobs._hold_blocked_ebay_jobs(EbayListingBlocked(listing_block_message(BLOCKED_BODY)))

    session.expire_all()
    held = session.query(Job).filter(Job.action == "ebay-list").all()
    assert [j.status for j in held] == ["failed"] * 5
    assert all("held:" in j.result for j in held)
    # the Vinted side of the queue is untouched — it isn't blocked
    vinted = session.query(Job).filter(Job.action == "vinted-draft").one()
    assert vinted.status == "queued"
    assert sent and "held 5 queued eBay job(s)" in sent[0]


def test_other_failures_do_not_hold_the_queue(session, monkeypatch):
    from app import jobs
    from app.models import Item, Job, generate_sku

    item = Item(sku=generate_sku(session), title="Thing")
    session.add(item)
    session.flush()
    session.add(Job(item_id=item.id, action="ebay-list", status="queued"))
    session.commit()

    jobs._hold_blocked_ebay_jobs(EbayError("category 12345 is invalid"))

    session.expire_all()
    assert session.query(Job).one().status == "queued"
