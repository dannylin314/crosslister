"""Job lots: what a batch cost, and what it earned.

Buying multiple is the strongest predictor of whether a lot makes money, so the
app holds the lot rather than a per-item cost typed by hand: change what the lot
cost and every piece in it follows.
"""
from decimal import Decimal

from app.models import Item, ItemStatus, Lot


def make_lot(session, units=10, cost="100.00", **kw):
    lot = Lot(name=kw.pop("name", "Test lot"), unit_count=units,
              total_cost=Decimal(cost), **kw)
    session.add(lot)
    session.flush()
    return lot


def add_item(session, lot, price="25.00", sold=0):
    item = Item(sku=f"CL-L{session.query(Item).count():03d}", title="A piece",
                price=Decimal(price), quantity_sold=sold,
                status=ItemStatus.LISTED, lot_id=lot.id, cost=lot.cost_each)
    session.add(item)
    session.flush()
    return item


def test_cost_each_is_the_lot_divided_by_what_came_in_it(session):
    assert make_lot(session, 15, "190.00").cost_each == Decimal("12.67")


def test_a_lot_with_no_pieces_costs_nothing_each(session):
    """Rather than dividing by zero."""
    assert make_lot(session, 0, "100.00").cost_each == Decimal("0")


def test_revenue_counts_each_unit_sold(session):
    lot = make_lot(session, 10, "100.00")
    add_item(session, lot, "30.00", sold=1)
    add_item(session, lot, "20.00", sold=2)
    assert lot.revenue == Decimal("70.00")


def test_profit_only_charges_the_cost_of_what_sold(session):
    """Unsold stock is not a loss yet — it's stock."""
    lot = make_lot(session, 10, "100.00")          # £10 each
    add_item(session, lot, "30.00", sold=1)
    assert lot.cost_of_sold == Decimal("10.00")
    assert lot.profit == Decimal("20.00")


def test_margin_is_profit_over_revenue(session):
    lot = make_lot(session, 10, "100.00")
    add_item(session, lot, "40.00", sold=1)
    assert lot.margin == Decimal("75.0")


def test_a_lot_that_has_sold_nothing_reports_zero_not_an_error(session):
    lot = make_lot(session, 10, "100.00")
    add_item(session, lot, "30.00", sold=0)
    assert lot.revenue == 0 and lot.profit == 0
    assert lot.margin == 0 and lot.multiple == 0


def test_the_buying_multiple_is_average_sale_over_cost_each(session):
    lot = make_lot(session, 10, "100.00")          # £10 each
    add_item(session, lot, "28.00", sold=1)
    assert lot.multiple == Decimal("2.80")


def test_sold_through_is_of_what_was_bought_not_what_is_listed(session):
    lot = make_lot(session, 20, "200.00")
    add_item(session, lot, "30.00", sold=5)
    assert lot.sold_through == 25


def test_money_still_tied_up_is_the_unsold_pieces_at_cost(session):
    lot = make_lot(session, 12, "637.50")          # £53.12 each
    add_item(session, lot, "70.00", sold=3)
    assert lot.unsold_value_at_cost == Decimal("478.08")


def test_the_lots_page_lists_them(session, client):
    make_lot(session, 15, "190.00", name="Carpenter jorts")
    session.commit()
    page = client.get("/lots").text
    assert "Carpenter jorts" in page and "12.67" in page


def test_assigning_items_sets_their_cost_from_the_lot(session, client):
    lot = make_lot(session, 10, "150.00")
    item = Item(sku="CL-ASSIGN", title="A piece", status=ItemStatus.UNLISTED)
    session.add(item)
    session.commit()

    client.post("/lots/assign", data={"lot_id": str(lot.id), "item_ids": [item.id]},
                follow_redirects=False)
    session.refresh(item)
    assert item.lot_id == lot.id
    assert item.cost == Decimal("15.00")


def test_taking_an_item_out_of_a_lot_clears_its_cost(session, client):
    lot = make_lot(session, 10, "150.00")
    item = add_item(session, lot)
    session.commit()

    client.post("/lots/assign", data={"lot_id": "0", "item_ids": [item.id]},
                follow_redirects=False)
    session.refresh(item)
    assert item.lot_id is None and item.cost is None


def test_deleting_a_lot_keeps_its_items(session, client):
    """The stock still exists — only the costing goes."""
    lot = make_lot(session, 10, "150.00")
    item = add_item(session, lot)
    session.commit()
    item_id, lot_id = item.id, lot.id      # read before the row goes

    client.post(f"/lots/{lot_id}/delete", follow_redirects=False)
    session.expire_all()          # the route committed in its own session
    kept = session.get(Item, item_id)
    assert kept is not None, "deleting a lot must not cascade into the stock"
    assert kept.lot_id is None
    assert session.get(Lot, lot_id) is None


def test_editing_a_lot_repushes_the_cost_to_every_item(session, client):
    lot = make_lot(session, 10, "100.00")
    item = add_item(session, lot)
    session.commit()

    client.post(f"/lots/{lot.id}/edit",
                data={"name": lot.name, "unit_count": "10", "total_cost": "250.00"},
                follow_redirects=False)
    session.refresh(item)
    assert item.cost == Decimal("25.00"), "cost is derived, never left stale"


def test_the_inventory_can_be_filtered_to_items_with_no_lot(session, client):
    lot = make_lot(session, 10, "100.00")
    in_lot = add_item(session, lot)
    loose = Item(sku="CL-LOOSE", title="Unassigned piece", status=ItemStatus.UNLISTED)
    session.add(loose)
    session.commit()

    page = client.get("/?lot=none").text
    assert "Unassigned piece" in page
    assert in_lot.sku not in page
