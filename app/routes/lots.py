"""Job lots: what a batch of stock cost, and what it earned.

Stock is bought in lots — 15 carpenter jorts for £190, 20 Carhartt jeans for
£432.92 — and the buying multiple (what a piece sells for over what it cost) is
the strongest predictor of whether a lot makes money. Holding lots here means
each item's cost is derived rather than typed, and sell-through, margin and
money-still-tied-up fall out of the sale data the app already has.
"""
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import Item, Lot, log_action
from app.templating import templates

router = APIRouter()


def _money(raw: str) -> Decimal:
    try:
        return Decimal(str(raw).replace("£", "").replace(",", "").strip() or "0")
    except InvalidOperation:
        return Decimal("0")


def _int(raw: str) -> int:
    try:
        return max(0, int(str(raw).strip() or 0))
    except ValueError:
        return 0


@router.get("/lots", response_class=HTMLResponse)
def lots_page(request: Request, session: Session = Depends(get_session)):
    lots = session.scalars(select(Lot).order_by(Lot.id.desc())).all()
    rows = sorted(lots, key=lambda l: l.profit, reverse=True)

    totals = {
        "spent": sum((Decimal(l.total_cost or 0) for l in lots), Decimal("0")),
        "revenue": sum((l.revenue for l in lots), Decimal("0")),
        "profit": sum((l.profit for l in lots), Decimal("0")),
        "tied_up": sum((l.unsold_value_at_cost for l in lots), Decimal("0")),
        "bought": sum(l.unit_count for l in lots),
        "sold": sum(sum(i.quantity_sold for i in l.items) for l in lots),
    }
    unassigned = session.scalars(
        select(Item).where(Item.lot_id.is_(None))).all()

    return templates.TemplateResponse(request, "lots.html", {
        "rows": rows,
        "totals": totals,
        "unassigned": len(unassigned),
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


@router.post("/lots/new")
def create_lot(
    session: Session = Depends(get_session),
    name: str = Form(...),
    unit_count: str = Form("0"),
    total_cost: str = Form("0"),
    supplier: str = Form(""),
    season: str = Form(""),
    notes: str = Form(""),
):
    if not name.strip():
        return RedirectResponse("/lots?error=" + quote("Give the lot a name."),
                                status_code=303)
    lot = Lot(name=name.strip()[:80], supplier=supplier.strip()[:80],
              notes=notes.strip(), season=season.strip()[:20],
              unit_count=_int(unit_count), total_cost=_money(total_cost))
    session.add(lot)
    session.flush()
    log_action(session, "lot.create", detail=f"{lot.name}: {lot.unit_count} "
                                            f"pieces for £{lot.total_cost}")
    session.commit()
    return RedirectResponse("/lots?msg=" + quote(
        f"Added “{lot.name}” — £{lot.cost_each} a piece."), status_code=303)


@router.post("/lots/{lot_id}/edit")
def edit_lot(
    lot_id: int,
    session: Session = Depends(get_session),
    name: str = Form(...),
    unit_count: str = Form("0"),
    total_cost: str = Form("0"),
    supplier: str = Form(""),
    season: str = Form(""),
    notes: str = Form(""),
):
    lot = session.get(Lot, lot_id)
    if lot is None:
        return RedirectResponse("/lots?error=Lot not found", status_code=303)
    lot.name = name.strip()[:80] or lot.name
    lot.supplier = supplier.strip()[:80]
    lot.season = season.strip()[:20]
    lot.notes = notes.strip()
    lot.unit_count = _int(unit_count)
    lot.total_cost = _money(total_cost)
    _apply_cost_to_items(session, lot)
    log_action(session, "lot.edit", detail=f"{lot.name}: {lot.unit_count} "
                                           f"pieces for £{lot.total_cost}")
    session.commit()
    return RedirectResponse("/lots?msg=" + quote(
        f"Updated “{lot.name}” — £{lot.cost_each} a piece."), status_code=303)


@router.post("/lots/{lot_id}/delete")
def delete_lot(lot_id: int, session: Session = Depends(get_session)):
    """Drop the lot. Its items stay — they just lose the cost that came from it."""
    lot = session.get(Lot, lot_id)
    if lot is None:
        return RedirectResponse("/lots?error=Lot not found", status_code=303)
    name, freed = lot.name, len(lot.items)
    for item in lot.items:
        item.lot_id = None
    session.delete(lot)
    log_action(session, "lot.delete", detail=f"{name}; {freed} item(s) unassigned")
    session.commit()
    return RedirectResponse("/lots?msg=" + quote(
        f"Deleted “{name}”. {freed} item(s) kept, without a lot."),
        status_code=303)


@router.post("/lots/assign")
def assign_items(
    session: Session = Depends(get_session),
    lot_id: str = Form(...),
    item_ids: list[int] = Form(default=[]),
    next: str = Form("/lots"),
):
    """Put the selected items in a lot (or take them out of one)."""
    if not item_ids:
        return RedirectResponse(next + "?error=" + quote("Select some items first."),
                                status_code=303)
    lot = session.get(Lot, int(lot_id)) if lot_id.strip("-").isdigit() and \
        int(lot_id) > 0 else None
    if lot_id and lot_id != "0" and lot is None:
        return RedirectResponse(next + "?error=Lot not found", status_code=303)

    moved = 0
    for item in session.scalars(select(Item).where(Item.id.in_(item_ids))).all():
        item.lot_id = lot.id if lot else None
        item.cost = lot.cost_each if lot else None
        moved += 1
    log_action(session, "lot.assign",
               detail=f"{moved} item(s) -> {lot.name if lot else 'no lot'}")
    session.commit()
    note = (f"{moved} item(s) moved into “{lot.name}” at £{lot.cost_each} each"
            if lot else f"{moved} item(s) taken out of their lot")
    return RedirectResponse(next + "?msg=" + quote(note), status_code=303)


def _apply_cost_to_items(session: Session, lot: Lot) -> int:
    """Push the lot's per-piece cost onto its items.

    Cost is derived, not typed: change what the lot cost or how many came in it
    and every piece follows, so the margin can never drift from the receipt."""
    each = lot.cost_each
    for item in lot.items:
        item.cost = each
    return len(lot.items)
