"""The listing plan page.

Items are queued per account and spread so both accounts hold a similar mix of
brand-new and used stock — one wardrobe full of new-with-tags and another full
of used reads as two different kinds of seller.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import (Condition, Item, ItemStatus, QueueEntry, VintedAccount)

NEW = Condition.NEW_WITH_TAGS
USED = Condition.VERY_GOOD


@pytest.fixture()
def two_accounts(session):
    """Exactly two enabled accounts, as in the real setup.

    The app seeds a default account on first run; the plan only ever uses
    ENABLED accounts (closed-account and the others are disabled), so anything already
    there is switched off rather than deleted."""
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    accounts = [VintedAccount(label="seller-one", profile_dir="p1", enabled=True),
                VintedAccount(label="seller-two", profile_dir="p2", enabled=True)]
    session.add_all(accounts)
    session.commit()
    return accounts


def entries(session):
    """Re-read the plan. The test session's read transaction predates the
    client's write, so it has to be ended before the rows show up."""
    session.rollback()
    return session.scalars(select(QueueEntry)).all()


def add_item(session, sku, brand, condition, status=ItemStatus.UNLISTED,
             ready=True):
    # ready_to_list defaults True here: these tests are about the plan's
    # balancing, and the ready pool has its own tests.
    item = Item(sku=sku, title=f"{brand} {sku}", brand=brand, condition=condition,
                price=Decimal("20.00"), quantity=1, status=status,
                ready_to_list=ready)
    session.add(item)
    session.commit()
    return item


def test_the_page_loads_with_nothing_queued(client, two_accounts):
    response = client.get("/plan")
    assert response.status_code == 200
    assert "seller-one" in response.text


def test_adding_items_balances_them_across_accounts(client, session, two_accounts):
    items = [add_item(session, f"CL-N{n}", f"Brand{n}", NEW) for n in range(4)]
    client.post("/plan/add", data={"item_ids": [i.id for i in items],
                                   "account_id": 0})
    queued = entries(session)
    assert len(queued) == 4
    per_account = {}
    for entry in queued:
        per_account[entry.account_id] = per_account.get(entry.account_id, 0) + 1
    assert sorted(per_account.values()) == [2, 2]


def test_a_named_account_takes_everything_you_give_it(client, session, two_accounts):
    items = [add_item(session, f"CL-P{n}", f"Brand{n}", USED) for n in range(3)]
    client.post("/plan/add", data={"item_ids": [i.id for i in items],
                                   "account_id": two_accounts[1].id})
    assert {e.account_id for e in entries(session)} == {two_accounts[1].id}


def test_new_and_used_are_mixed_on_each_account(client, session, two_accounts):
    for n in range(2):
        add_item(session, f"CL-NEW{n}", f"B{n}", NEW)
        add_item(session, f"CL-USED{n}", f"C{n}", USED)
    ids = [i.id for i in session.scalars(select(Item)).all()]
    client.post("/plan/add", data={"item_ids": ids, "account_id": 0})

    queued = entries(session)
    for account in two_accounts:
        mine = [e for e in queued if e.account_id == account.id]
        kinds = {e.item.condition for e in mine}
        assert NEW in kinds and USED in kinds, kinds


def test_an_entry_can_be_moved_to_the_other_account(client, session, two_accounts):
    item = add_item(session, "CL-MOVE", "Nike", USED)
    client.post("/plan/add", data={"item_ids": [item.id],
                                   "account_id": two_accounts[0].id})
    entry = entries(session)[0]
    client.post("/plan/move", data={"entry_id": entry.id,
                                    "account_id": two_accounts[1].id})
    assert entries(session)[0].account_id == two_accounts[1].id


def test_an_entry_can_be_removed(client, session, two_accounts):
    item = add_item(session, "CL-DROP", "Nike", USED)
    client.post("/plan/add", data={"item_ids": [item.id], "account_id": 0})
    entry = entries(session)[0]
    client.post("/plan/remove", data={"entry_id": entry.id})
    assert entries(session) == []


def test_rebalance_evens_out_a_lopsided_plan(client, session, two_accounts):
    items = [add_item(session, f"CL-L{n}", f"B{n}", NEW) for n in range(4)]
    client.post("/plan/add", data={"item_ids": [i.id for i in items],
                                   "account_id": two_accounts[0].id})
    client.post("/plan/rebalance", data={})
    per_account = {}
    for entry in entries(session):
        per_account[entry.account_id] = per_account.get(entry.account_id, 0) + 1
    assert sorted(per_account.values()) == [2, 2]


def test_live_items_are_not_offered_for_queueing(client, session, two_accounts):
    add_item(session, "CL-LIVE", "Nike", USED, status=ItemStatus.LISTED)
    add_item(session, "CL-FREE", "Puma", USED)
    response = client.get("/plan")
    assert "CL-FREE" in response.text
    assert "CL-LIVE" not in response.text


def test_an_item_already_queued_isnt_offered_twice(client, session, two_accounts):
    item = add_item(session, "CL-ONCE", "Nike", USED)
    client.post("/plan/add", data={"item_ids": [item.id], "account_id": 0})
    body = client.get("/plan").text
    # It shows in its lane, but there is nothing left to add.
    assert "CL-ONCE" in body
    assert "already in the plan" in body


def test_clearing_empties_the_plan(client, session, two_accounts):
    items = [add_item(session, f"CL-C{n}", f"B{n}", USED) for n in range(3)]
    client.post("/plan/add", data={"item_ids": [i.id for i in items],
                                   "account_id": 0})
    client.post("/plan/clear", data={"account_id": 0})
    assert entries(session) == []
