"""The plan draws from a pool you mark, not from everything you own.

Adding stock to the app doesn't mean it's ready to sell — photos, price and
description come later. The listing plan is a commitment to list, so it only
offers items marked ready.
"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import Condition, Item, ItemStatus, VintedAccount


@pytest.fixture()
def accounts(session):
    for existing in session.scalars(select(VintedAccount)).all():
        existing.enabled = False
    pair = [VintedAccount(label="one", profile_dir="p1", enabled=True),
            VintedAccount(label="two", profile_dir="p2", enabled=True)]
    session.add_all(pair)
    session.commit()
    return pair


def reread(session, sku):
    """Re-read from the database. The test session caches the object it made,
    so it can't see what the request wrote until its transaction ends."""
    session.rollback()
    session.expire_all()
    return session.execute(select(Item).where(Item.sku == sku)).scalar_one()


def add(session, sku, ready=False, status=ItemStatus.UNLISTED):
    item = Item(sku=sku, title=f"Thing {sku}", brand="Nike", price=Decimal("20"),
                quantity=1, condition=Condition.VERY_GOOD, status=status,
                ready_to_list=ready)
    session.add(item)
    session.commit()
    return item


def test_an_unmarked_item_is_not_offered(client, session, accounts):
    add(session, "CL-NOTREADY")
    body = client.get("/plan").text
    assert "CL-NOTREADY" not in body
    assert "Nothing is marked" in body


def test_a_ready_item_is_offered(client, session, accounts):
    add(session, "CL-READY", ready=True)
    assert "CL-READY" in client.get("/plan").text


def test_marking_ready_from_inventory(client, session, accounts):
    item = add(session, "CL-MARK")
    client.post("/items/ready", data={"item_ids": [item.id], "ready": "1"})
    assert reread(session, "CL-MARK").ready_to_list is True
    assert "CL-MARK" in client.get("/plan").text


def test_taking_an_item_back_out_of_the_pool(client, session, accounts):
    item = add(session, "CL-UNMARK", ready=True)
    client.post("/items/ready", data={"item_ids": [item.id], "ready": "0"})
    assert reread(session, "CL-UNMARK").ready_to_list is False
    assert "CL-UNMARK" not in client.get("/plan").text


def test_a_ready_item_that_is_already_live_is_not_offered(client, session, accounts):
    add(session, "CL-LIVE", ready=True, status=ItemStatus.LISTED)
    assert "CL-LIVE" not in client.get("/plan").text


def test_marking_many_at_once(client, session, accounts):
    items = [add(session, f"CL-B{n}") for n in range(4)]
    client.post("/items/ready",
                data={"item_ids": [i.id for i in items], "ready": "1"})
    assert all(reread(session, f"CL-B{n}").ready_to_list for n in range(4))


def test_the_count_of_ready_items_is_shown(client, session, accounts):
    for n in range(3):
        add(session, f"CL-C{n}", ready=True)
    assert "of your 3" in client.get("/plan").text
