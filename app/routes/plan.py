"""The listing plan: what gets listed next, on which account, in what order.

Separate from the job queue. A Job is browser work to run now; a plan entry is
a decision about what to list over the coming days, and the listing window
works through each account's plan in order.

Two rules shape it, both from how a wardrobe reads to a buyer:
  - the accounts hold a similar mix of brand-new and used stock, rather than
    one looking like a shop and the other like a wardrobe clear-out;
  - within an account, brand-new items and repeated brands don't come out back
    to back.
"""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from collections import Counter
from datetime import datetime, timedelta, timezone

from app.auto_list import (account_mix, allowance, brand_concentration,
                           choose_account, imbalance, in_window, is_new,
                           list_order, order_warnings, rebalance_moves,
                           window_label)
from app.db import get_session, session_scope
from app.models import (Item, ItemStatus, Job, Listing, ListingStatus,
                        Platform, QueueEntry, VintedAccount, log_action,
                        utcnow)
from app.templating import templates

router = APIRouter()


def _accounts(session: Session) -> list[VintedAccount]:
    return list(session.scalars(
        select(VintedAccount).where(VintedAccount.enabled == True)  # noqa: E712
        .order_by(VintedAccount.id)).all())


def _queued(session: Session) -> list[QueueEntry]:
    return list(session.scalars(
        select(QueueEntry).where(QueueEntry.status == "queued")
        .order_by(QueueEntry.account_id, QueueEntry.position)).all())


def _waiting(session: Session) -> list[QueueEntry]:
    """Entries pressed for outside listing hours: decided, not yet started."""
    return list(session.scalars(
        select(QueueEntry).where(QueueEntry.status == "waiting")
        .order_by(QueueEntry.account_id, QueueEntry.position)).all())


class _LiveEntry:
    """A live listing in the shape the balancing functions expect."""

    def __init__(self, account_id: int, item: Item):
        self.account_id, self.item = account_id, item


def _live_on(session: Session, account_id: int) -> dict:
    """What this account currently has for sale, not just what's queued.

    The queue only says what's coming; the mix that matters to a browsing
    buyer is what's live on the account right now."""
    listings = session.scalars(select(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.account_id == account_id,
        Listing.status == ListingStatus.ACTIVE)).all()
    items = [l.item for l in listings if l.item is not None]
    brands = Counter((i.brand or "—").strip() for i in items)
    return {"total": len(items),
            "new": sum(1 for i in items if is_new(i)),
            "used": sum(1 for i in items if not is_new(i)),
            "brands": brands.most_common()}


def _renumber(session: Session, account_id: int) -> None:
    """Keep positions dense and in listing order for one account."""
    entries = [e for e in _queued(session) if e.account_id == account_id]
    ordered = list_order([e.item for e in entries])
    by_item = {e.item_id: e for e in entries}
    for position, item in enumerate(ordered):
        by_item[item.id].position = position


# ---- pacing ----

def _pacing() -> dict:
    """The rations from config.yaml. Read live, so a hand-edit takes effect
    without a restart — the same treatment the pause date gets."""
    from app.config import load_yaml_live
    cfg = (load_yaml_live().get("vinted", {}) or {})
    limit = int(cfg.get("plan_daily_limit", 3) or 0)
    # Sundays carry the week's browsing, so the day gets its own cap.
    sunday = cfg.get("plan_daily_limit_sunday")
    if sunday not in (None, "") and datetime.now().weekday() == 6:
        limit = int(sunday or 0)
    return {
        "limit": limit,
        "start": int(cfg.get("plan_window_start", 18) or 0),
        "end": int(cfg.get("plan_window_end", 23) or 0),
    }


def _local_midnight_utc() -> datetime:
    """Start of the local day, as UTC — what the timestamps are stored in.

    Counting by UTC date would put a 23:30 listing on the wrong day, which is
    inside the listing window and so exactly when it would happen."""
    local = datetime.now().astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc)


def _listed_today(session: Session, account_id: int) -> int:
    """Listings published on this account today, however they were started.

    Anything already queued counts too: two presses of the button a minute
    apart must not each see an empty day and both spend the whole allowance."""
    since = _local_midnight_utc()
    live = session.scalar(select(func.count()).select_from(Listing).where(
        Listing.platform == Platform.VINTED,
        Listing.account_id == account_id,
        Listing.created_at >= since)) or 0
    pending = session.scalar(select(func.count()).select_from(Job).where(
        Job.action == "vinted-list",
        Job.account_id == account_id,
        Job.status.in_(("queued", "running")))) or 0
    return live + pending


@router.get("/plan", response_class=HTMLResponse)
def plan_page(request: Request, session: Session = Depends(get_session)):
    accounts = _accounts(session)
    entries = _queued(session)
    held = _waiting(session)
    mix = account_mix(entries)
    rations = _pacing()

    lanes = []
    for account in accounts:
        mine = [e for e in entries if e.account_id == account.id]
        counts = mix.get(account.id) or {"new": 0, "used": 0}
        lanes.append({
            "account": account,
            "entries": mine,
            "new": counts["new"],
            "used": counts["used"],
            "warnings": order_warnings([e.item for e in mine]),
            "live": _live_on(session, account.id),
            "waiting": [e for e in held if e.account_id == account.id],
            "today": _listed_today(session, account.id),
            "left": allowance(rations["limit"], _listed_today(session, account.id)),
        })

    # What's LIVE is what a buyer sees, so the optimiser reads that too.
    live_entries = [
        _LiveEntry(l.account_id, l.item) for l in session.scalars(select(Listing).where(
            Listing.platform == Platform.VINTED,
            Listing.status == ListingStatus.ACTIVE,
            Listing.account_id.isnot(None))).all() if l.item is not None]
    live_mix = account_mix(live_entries)
    advice = {
        "score": imbalance(live_mix),
        "moves": len(rebalance_moves(live_entries, [a.id for a in accounts])),
        "brands": {account_id: brand_concentration(live_entries).get(account_id)
                   for account_id in [a.id for a in accounts]},
    }

    queued_ids = {e.item_id for e in entries}
    # Only what's been marked ready to list. Everything else in inventory may
    # still be waiting on photos, a price or a description, and the plan is a
    # commitment to list — not a list of everything owned.
    available = [i for i in session.scalars(
        select(Item).where(Item.ready_to_list == True)  # noqa: E712
        .order_by(Item.title)).all()
        if i.id not in queued_ids
        and i.status in (ItemStatus.UNLISTED, ItemStatus.DRAFT, ItemStatus.DELISTED)
        and (i.quantity or 0) > 0]
    ready_total = session.scalar(select(func.count()).select_from(Item)
                                 .where(Item.ready_to_list == True))  # noqa: E712

    return templates.TemplateResponse(request, "plan.html", {
        "lanes": lanes,
        "available": available,
        "is_new": is_new,
        "total": len(entries),
        "advice": advice,
        "ready_total": ready_total,
        "limit": rations["limit"],
        "window": window_label(rations["start"], rations["end"]),
        "in_window": in_window(datetime.now(), rations["start"], rations["end"]),
        "msg": request.query_params.get("msg", ""),
        "error": request.query_params.get("error", ""),
    })


@router.post("/plan/add")
def plan_add(item_ids: list[int] = Form(default=[]),
             account_id: int = Form(0),
             session: Session = Depends(get_session)):
    """Queue items. account_id 0 means "balance them across the accounts"."""
    accounts = _accounts(session)
    if not accounts or not item_ids:
        return RedirectResponse("/plan", status_code=303)

    ids = [a.id for a in accounts]
    entries = _queued(session)
    mix = account_mix(entries)
    next_position = max((e.position for e in entries), default=-1) + 1

    added = 0
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is None:
            continue
        target = account_id if account_id in ids else choose_account(item, ids, mix)
        session.add(QueueEntry(item_id=item.id, account_id=target,
                               position=next_position, status="queued"))
        counts = mix.setdefault(target, {"new": 0, "used": 0})
        counts["new" if is_new(item) else "used"] += 1
        next_position += 1
        added += 1

    session.flush()
    for account in accounts:
        _renumber(session, account.id)
    log_action(session, "plan.add",
               detail=f"queued {added} item(s)"
                      + ("" if account_id else " balanced across accounts"))
    session.commit()
    return RedirectResponse("/plan", status_code=303)


@router.post("/plan/remove")
def plan_remove(entry_id: int = Form(...), session: Session = Depends(get_session)):
    entry = session.get(QueueEntry, entry_id)
    if entry is not None:
        account_id, sku = entry.account_id, entry.item.sku
        session.delete(entry)
        session.flush()
        _renumber(session, account_id)
        log_action(session, "plan.remove", sku=sku, detail="removed from the plan")
        session.commit()
    return RedirectResponse("/plan", status_code=303)


@router.post("/plan/move")
def plan_move(entry_id: int = Form(...), account_id: int = Form(...),
              session: Session = Depends(get_session)):
    """Move one entry to the other account, by hand."""
    entry = session.get(QueueEntry, entry_id)
    account = session.get(VintedAccount, account_id)
    if entry is not None and account is not None:
        was, entry.account_id = entry.account_id, account_id
        session.flush()
        _renumber(session, was)
        _renumber(session, account_id)
        log_action(session, "plan.move", sku=entry.item.sku,
                   detail=f"moved to {account.label}")
        session.commit()
    return RedirectResponse("/plan", status_code=303)


@router.post("/plan/rebalance")
def plan_rebalance(session: Session = Depends(get_session)):
    """Re-spread everything queued across the accounts from scratch.

    For after a big batch goes in on one account, or stock is added unevenly."""
    accounts = _accounts(session)
    entries = _queued(session)
    if not accounts or not entries:
        return RedirectResponse("/plan", status_code=303)

    from app.auto_list import plan_queue
    ids = [a.id for a in accounts]
    plan = plan_queue([e.item for e in entries], ids)
    by_item = {e.item_id: e for e in entries}
    for account_id, items in plan.items():
        for position, item in enumerate(items):
            entry = by_item[item.id]
            entry.account_id = account_id
            entry.position = position
    log_action(session, "plan.rebalance",
               detail=f"{len(entries)} item(s) re-spread across "
                      f"{len(accounts)} account(s)")
    session.commit()
    return RedirectResponse("/plan", status_code=303)


@router.post("/plan/optimise")
def plan_optimise(session: Session = Depends(get_session)):
    """Move as few queued items as possible to even the two accounts out."""
    accounts = _accounts(session)
    entries = _queued(session)
    if len(accounts) < 2 or not entries:
        return RedirectResponse("/plan", status_code=303)

    moves = rebalance_moves(entries, [a.id for a in accounts])
    labels = {a.id: a.label for a in accounts}
    for entry, _source, target in moves:
        entry.account_id = target
    session.flush()
    for account in accounts:
        _renumber(session, account.id)
    log_action(session, "plan.optimise",
               detail=(f"moved {len(moves)} item(s) to even the mix: "
                       + "; ".join(f"{e.item.sku} -> {labels.get(t, t)}"
                                   for e, _s, t in moves[:6]))
               if moves else "already balanced — nothing moved")
    session.commit()
    return RedirectResponse("/plan", status_code=303)


def _ready_to_go(entry, account_id: int) -> bool:
    """The same checks the inventory's bulk queue makes. A sold item, one with
    no photos, or one already live on this very account must not go out."""
    item = entry.item
    if item is None or item.status == ItemStatus.SOLD or not item.photos:
        return False
    if (item.quantity or 0) <= 0:
        return False
    return not any(l.platform == Platform.VINTED
                   and l.status == ListingStatus.ACTIVE
                   and l.account_id == account_id for l in item.listings)


def _hand_over(session: Session, entries, account, count: int, limit: int) -> int:
    """Turn up to `count` of this account's entries into listing jobs.

    Bounded by whatever today's allowance has left, which is re-read here
    rather than passed in: releasing waiting work happens hours after the
    press, and the day may have been spent in between."""
    from app import jobs
    left = allowance(limit, _listed_today(session, account.id))
    taken = 0
    for entry in entries:
        if taken >= min(count, left):
            break
        if not _ready_to_go(entry, account.id):
            continue
        if not jobs.enqueue_in(session, entry.item_id, "vinted-list", account.id):
            continue      # already in the job queue
        # The entry leaves the plan the moment it's handed over, so a second
        # press can't queue it twice. The job queue owns it from here.
        entry.status = "listing"
        entry.listed_at = utcnow()
        entry.note = "handed to the job queue"
        taken += 1
    return taken


def release_waiting() -> int:
    """Start the listings that were waiting for the window to open.

    Pressing "List next" outside listing hours doesn't refuse and doesn't
    publish at 2am — it marks the entries waiting, and this releases them once
    the clock says so. Called by the scheduler every few minutes; it does
    nothing at all until there is waiting work AND it is the right time."""
    from app.accounts import is_paused
    from app.config import vinted_paused
    if vinted_paused():
        return 0
    rations = _pacing()
    if not in_window(datetime.now(), rations["start"], rations["end"]):
        return 0

    released = 0
    with session_scope() as session:
        waiting = list(session.scalars(
            select(QueueEntry).where(QueueEntry.status == "waiting")
            .order_by(QueueEntry.account_id, QueueEntry.position)).all())
        if not waiting:
            return 0
        for account in _accounts(session):
            if is_paused(session, account.id):
                continue
            mine = [e for e in waiting if e.account_id == account.id]
            if not mine:
                continue
            released += _hand_over(session, mine, account,
                                   len(mine), rations["limit"])
        if released:
            log_action(session, "plan.released",
                       detail=f"window opened — started {released} waiting listing(s)")
    return released


@router.post("/plan/list-next")
def plan_list_next(count: int = Form(1), now: str = Form(""),
                   session: Session = Depends(get_session)):
    """Hand the next few plan entries over for listing, per account.

    Inside the listing window they go to the job queue now. Outside it they
    are marked waiting and start by themselves when the window opens — the
    press is the decision, the clock only decides when.

    `now` is the second button: go immediately whatever the hour. For a
    Saturday afternoon, or when you are sat watching the browser work. It
    overrides the WINDOW only — the daily cap is about volume, which is what
    a commercial-selling restriction actually reads, so it still applies.

    `count` is per account. The daily cap is applied at the moment work
    actually starts, not when the button is pressed.
    """
    from app.accounts import is_paused
    from app.config import vinted_paused

    def back(msg: str = "", error: str = ""):
        from urllib.parse import quote
        query = f"?msg={quote(msg)}" if msg else f"?error={quote(error)}" if error else ""
        return RedirectResponse(f"/plan{query}", status_code=303)

    if vinted_paused():
        return back(error="Vinted is paused until the date in config.yaml — "
                          "nothing was queued.")

    rations = _pacing()
    override = bool(now)
    now_is_listing_time = override or in_window(datetime.now(), rations["start"],
                                                rations["end"])
    count = max(1, min(int(count or 1), 20))
    accounts = _accounts(session)
    entries = _queued(session)
    started = waiting = 0
    notes, blocked = [], []

    for account in accounts:
        if is_paused(session, account.id):
            blocked.append(f"{account.label} is paused")
            continue
        mine = [e for e in entries if e.account_id == account.id]
        if not mine:
            continue
        if now_is_listing_time:
            taken = _hand_over(session, mine, account, count, rations["limit"])
            if not taken and allowance(rations["limit"],
                                       _listed_today(session, account.id)) <= 0:
                blocked.append(f"{account.label} has had its "
                               f"{rations['limit']} for today")
            started += taken
            if taken:
                notes.append(f"{account.label}: {taken}")
        else:
            # Not listing hours. Mark them and let release_waiting() start them
            # when the window opens, so the press is remembered rather than
            # refused.
            held = 0
            for entry in mine:
                if held >= count:
                    break
                if not _ready_to_go(entry, account.id):
                    continue
                entry.status = "waiting"
                entry.note = f"waiting for {window_label(rations['start'], rations['end'])}"
                held += 1
            waiting += held
            if held:
                notes.append(f"{account.label}: {held}")

    if started or waiting:
        session.flush()
        for account in accounts:
            _renumber(session, account.id)
        detail = (f"queued {started} for listing"
                  + (" (window overridden)" if started and override else "")
                  if started else f"{waiting} waiting for the window")
        log_action(session, "plan.list_next", detail=f"{detail} ({'; '.join(notes)})")
        session.commit()
        if started:
            return back(msg=f"Listing {started} now — {'; '.join(notes)}. "
                            f"They run from the job queue.")
        opens = window_label(rations["start"], rations["end"])
        return back(msg=f"{waiting} waiting for {opens} — {'; '.join(notes)}. "
                        f"They start by themselves when the window opens.")

    session.rollback()
    why = "; ".join(blocked) if blocked else "nothing in the plan is ready to go"
    return back(error=f"Nothing queued: {why}.")


@router.post("/plan/unwait")
def plan_unwait(session: Session = Depends(get_session)):
    """Change your mind before the window opens — put waiting entries back."""
    held = _waiting(session)
    for entry in held:
        entry.status = "queued"
        entry.note = ""
    if held:
        session.flush()
        for account in _accounts(session):
            _renumber(session, account.id)
        log_action(session, "plan.unwait",
                   detail=f"{len(held)} put back in the plan, unstarted")
        session.commit()
    return RedirectResponse("/plan", status_code=303)


@router.post("/plan/clear")
def plan_clear(account_id: int = Form(0), session: Session = Depends(get_session)):
    entries = [e for e in _queued(session)
               if not account_id or e.account_id == account_id]
    for entry in entries:
        session.delete(entry)
    log_action(session, "plan.clear", detail=f"cleared {len(entries)} entries")
    session.commit()
    return RedirectResponse("/plan", status_code=303)
