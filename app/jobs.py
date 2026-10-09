"""Background job queue: run queued item tasks one at a time with a random gap
between each, so bulk browser actions (drafts, listings) are spaced out to keep
the Vinted footprint low. Persisted in the `jobs` table so it survives restarts.
"""
import random
import threading

from sqlalchemy import select

from app.config import load_yaml_live
from app.db import session_scope
from app.models import Item, Job, utcnow
from app.notifier import get_notifier

# action -> human label. The callables are resolved lazily in _run to avoid
# import cycles with the route modules.
ACTION_LABELS = {
    "ebay-list": "List on eBay",
    "vinted-draft": "Vinted draft",
    "vinted-list": "List on Vinted",
    "vinted-relist": "Relist on Vinted (new draft)",
    "vinted-delist": "Delist on Vinted",
    "vinted-update": "Update Vinted listing",
    "vinted-price": "Update Vinted price only",
}

# Browser actions a job needs to finish cleanly. A relist deletes the live
# listing and then reposts it as a draft — starting it with only one slot left
# leaves the item deleted with nothing to publish.
ACTION_SLOTS = {"vinted-relist": 2}

_worker: threading.Thread | None = None
_stop = threading.Event()


def enqueue_in(session, item_id: int, action: str,
               account_id: int | None = None, payload: str = "") -> bool:
    """Queue a job on a session the caller already holds.

    Needed wherever queueing happens mid-transaction — a sale handler, say.
    Opening a second session there deadlocks: SQLite gives one writer, and the
    caller is already it."""
    if action not in ACTION_LABELS:
        return False
    dup = session.scalar(select(Job).where(
        Job.item_id == item_id, Job.action == action,
        Job.account_id == account_id,   # same item on another account is fine
        Job.status.in_(("queued", "running")),
    ))
    if dup is not None:
        return False
    session.add(Job(item_id=item_id, action=action, status="queued",
                    account_id=account_id, payload=payload))
    return True


def enqueue(item_id: int, action: str, account_id: int | None = None,
            payload: str = "") -> bool:
    """Add a job unless the same item+action is already queued/running.
    `account_id` picks the Vinted login a vinted-* job runs on; None resolves to
    the item's own account (its live/last Vinted listing) at run time."""
    with session_scope() as s:
        if not enqueue_in(s, item_id, action, account_id, payload):
            return False
    _wake()
    return True


def _run(action: str, item_id: int, account_id: int | None = None,
         payload: str = "") -> str:
    from app.accounts import ref_by_id
    from app.routes.vinted import (_crosslist_item_core, _resolve_account,
                                   _run_vinted_publish, _vinted_delist_core,
                                   _vinted_draft_core, _vinted_update_core,
                                   _vinted_relist_refresh_core)
    if action == "ebay-list":
        return _crosslist_item_core(item_id)
    # Vinted jobs run on the account the job was queued for; without one, the
    # item's own account (relists go back to the login they were live on).
    account = ref_by_id(account_id) if account_id else _resolve_account(item_id)
    if action == "vinted-relist":
        return _vinted_relist_refresh_core(item_id, account)
    if action == "vinted-delist":
        return _vinted_delist_core(item_id, account)
    if action == "vinted-update":
        return _vinted_update_core(item_id, account)
    if action == "vinted-price":
        return _vinted_update_core(item_id, account, price_only=True,
                                   percent_off=payload or None)
    if action == "vinted-draft":
        return _vinted_draft_core(item_id, account)
    if action == "vinted-list":
        with session_scope() as s:
            item = s.get(Item, item_id)
            sku = item.sku if item else "?"
            has_photos = bool(item and item.photos)
        if not has_photos:
            return f"{sku}: no photos"
        _run_vinted_publish(item_id, sku, account=account)
        return f"{sku}: Vinted publish attempted"
    return f"unknown action {action}"


def _is_transient(exc: Exception) -> bool:
    """True for failures that say nothing about the job itself — the browser was
    in use, or the account is paused right now. Marking those "failed" loses
    real work to a moment's overlap."""
    try:
        from app.platforms.vinted.session import VintedBusy, VintedPaused
    except Exception:
        return False
    return isinstance(exc, (VintedBusy, VintedPaused))


def _hold_blocked_ebay_jobs(exc: Exception) -> None:
    """eBay restricted the account from listing: every queued eBay job would
    fail the same way, so stop them all now. Firing dozens more rejected
    listing attempts at an account eBay has just actioned is the last thing it
    needs. They're marked failed with the reason — re-queue once it lifts."""
    try:
        from app.platforms.ebay.adapter import EbayListingBlocked
    except Exception:
        return
    if not isinstance(exc, EbayListingBlocked):
        return
    reason = str(exc)[:400]
    with session_scope() as s:
        waiting = s.scalars(select(Job).where(
            Job.status == "queued", Job.action.like("ebay%"))).all()
        for job in waiting:
            job.status = "failed"
            job.result = f"held: {reason}"
            job.finished_at = utcnow()
        held = len(waiting)
    if held:
        get_notifier().send(
            f"eBay listing is blocked on your account — held {held} queued eBay "
            f"job(s) instead of retrying them. {reason}")


def _last_vinted_account(session) -> int | None:
    """The account the most recent Vinted job actually ran on."""
    job = session.scalars(
        select(Job).where(Job.action.like("vinted%"),
                          Job.started_at.isnot(None),
                          Job.account_id.isnot(None))
        .order_by(Job.started_at.desc(), Job.id.desc()).limit(1)).first()
    return job.account_id if job is not None else None


def _in_price_drop_window(now=None) -> bool:
    """Is it a reasonable hour to mark something down?

    A price drop pushes a notification to everyone who favourited the item, so
    it arrives in someone's phone. 3am markdowns read as a machine working a
    wardrobe, which is the impression this whole app is arranged to avoid."""
    from app.auto_list import in_window
    from datetime import datetime
    cfg = load_yaml_live().get("vinted", {}) or {}
    start = int(cfg.get("price_drop_window_start", 9) or 0)
    end = int(cfg.get("price_drop_window_end", 21) or 0)
    return in_window(now or datetime.now(), start, end)


def _next_queued() -> tuple[int, str] | None:
    """The queued job to start now. While the Vinted hourly limiter is full,
    vinted-* jobs are skipped over so eBay jobs behind them still run.

    Vinted jobs ALTERNATE between accounts: six listings going up one wardrobe
    after another, then six on the next, reads as a bulk operation whoever is
    looking. Where another account has work waiting, it goes next. Queue order
    is otherwise kept, and a single account's queue still drains in order —
    alternating is a preference, never a reason to stall."""
    from app.config import vinted_paused
    paused = vinted_paused()
    with session_scope() as s:
        jobs = s.scalars(select(Job).where(Job.status == "queued")
                         .order_by(Job.created_at)).all()
        from app.accounts import is_paused
        waits: dict[str, float] = {}
        eligible = []
        for job in jobs:
            if job.action.startswith("vinted"):
                if paused:
                    continue  # suspension pause — leave queued, resume after
                if is_paused(s, job.account_id):
                    continue  # that account is paused — leave it queued too
                if job.action not in waits:
                    waits[job.action] = _vinted_slot_wait(job.action)
                if waits[job.action] > 0:
                    continue  # not enough slots for this job to finish cleanly
                if job.action == "vinted-price" and not _in_price_drop_window():
                    continue  # markdowns wait for normal hours — they notify
            eligible.append(job)
        if not eligible:
            return None

        head = eligible[0]
        if head.action.startswith("vinted"):
            last = _last_vinted_account(s)
            if last is not None and head.account_id == last:
                for job in eligible:
                    if (job.action.startswith("vinted")
                            and job.account_id is not None
                            and job.account_id != last):
                        return (job.id, job.action)
        return (head.id, head.action)


def _vinted_slot_wait(action: str = "") -> float:
    """Seconds until the Vinted hourly limiter can run `action` to completion
    (0 = now). Uses the same cap + persisted store as the adapter, so waiting
    here means the job won't burn its attempt on a RateLimited error — or, for
    a multi-step job, strand itself halfway through."""
    from app.platforms.vinted.util import RateLimiter
    cfg = load_yaml_live().get("vinted", {}) or {}
    limiter = RateLimiter(int(cfg.get("max_actions_per_hour", 20)))
    return limiter.seconds_until_slots(ACTION_SLOTS.get(action, 1))


def _gap_seconds(next_action: str) -> float:
    """Seconds to wait before starting the next queued job.

    Vinted actions drive a visible browser, so they keep a deliberate gap:
    `queue.min/max_interval_seconds` (default 30s). The older
    `min/max_interval_minutes` keys still work — they're read when the seconds
    ones aren't set — so an existing config.yaml keeps its old spacing.

    eBay is an official API with a generous daily quota and no ban risk, so it
    only takes a small courtesy delay (queue.ebay_interval_seconds, default 1s)
    to smooth transient errors.

    NB this gap is not the only pacing: `vinted.max_actions_per_hour` is a hard
    cap on browser tasks per rolling hour, and it binds first — shortening the
    gap moves the same number of actions closer together, it doesn't allow
    more of them."""
    cfg = load_yaml_live().get("queue", {}) or {}
    if next_action.startswith("vinted"):
        lo = _interval_seconds(cfg, "min", 30.0)
        hi = _interval_seconds(cfg, "max", 30.0)
        return random.uniform(lo, max(lo, hi))
    return max(0.0, float(cfg.get("ebay_interval_seconds", 1)))


def _interval_seconds(cfg: dict, bound: str, default: float) -> float:
    """queue.<bound>_interval_seconds, or the legacy _minutes key x 60."""
    seconds = cfg.get(f"{bound}_interval_seconds")
    if seconds is not None:
        return max(0.0, float(seconds))
    minutes = cfg.get(f"{bound}_interval_minutes")
    if minutes is not None:
        return max(0.0, float(minutes) * 60)
    return default


def _worker_loop() -> None:
    while not _stop.is_set():
        nxt = _next_queued()
        if nxt is None:
            _stop.wait(15)  # idle or all jobs rate-blocked — poll again soon
            continue
        job_id, _action = nxt
        with session_scope() as s:
            job = s.get(Job, job_id)
            if job is None or job.status != "queued":
                continue
            job.status = "running"
            job.started_at = utcnow()
            action, item_id = job.action, job.item_id
            account_id, payload = job.account_id, job.payload or ""
        try:
            result = _run(action, item_id, account_id, payload)
            status = "done"
        except Exception as exc:  # noqa: BLE001 — a job failure must not kill the worker
            result, status = str(exc)[:500], "failed"
            if _is_transient(exc):
                # Something else had the browser (an export, a manual action).
                # That's a collision, not a failed job — put it back.
                status, result = "queued", ""
            _hold_blocked_ebay_jobs(exc)
        with session_scope() as s:
            job = s.get(Job, job_id)
            if job is not None:
                job.status = status
                job.result = result
                job.finished_at = utcnow()
        get_notifier().send(f"Queue [{ACTION_LABELS.get(action, action)}]: {result}")
        # gap before the next job (only if more are waiting), sized to that job's
        # platform: long/human-like for Vinted, ~instant for eBay's API.
        nxt = _next_queued()
        if nxt is not None:
            _stop.wait(_gap_seconds(nxt[1]))


def _wake() -> None:
    # the worker polls every 15s when idle; nothing else needed to wake it
    pass


def _recover_stale_running() -> None:
    """Jobs left 'running' by a previous process (crash or uvicorn --reload
    restart) can never finish — put them back in the queue."""
    with session_scope() as s:
        for job in s.scalars(select(Job).where(Job.status == "running")).all():
            job.status = "queued"
            job.started_at = None


def start_worker() -> None:
    global _worker
    import os
    if os.environ.get("CROSSLISTER_NO_WORKER"):
        return  # disabled (tests)
    if _worker is not None and _worker.is_alive():
        return
    _recover_stale_running()
    _stop.clear()
    _worker = threading.Thread(target=_worker_loop, daemon=True, name="job-worker")
    _worker.start()


def stop_worker() -> None:
    _stop.set()
