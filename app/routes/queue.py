from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import jobs
from app.accounts import (account_id_for_item, default_account,
                          is_paused)
from app.db import get_session
from app.models import Item, Job
from app.templating import templates

router = APIRouter()


# Actions that CREATE a listing. These can go on any running account, so a
# paused one is never the answer. The rest (relist, update, delist, price) act
# on a listing that already exists, and that listing lives where it lives —
# they stay put and wait for their account to come back.
_NEW_LISTING_ACTIONS = ("vinted-list", "vinted-draft")


def _vinted_account(session: Session, action: str, account_id: int, item) -> int | None:
    """The Vinted account a queued job should run on: an explicitly chosen one,
    else the item's own (its live/last Vinted listing, else the default).
    eBay jobs carry no account.

    A new listing never resolves to a paused account. It used to: an item with
    no Vinted history fell through to the app default, which is the blocked
    closed-account, and the job then sat queued for ever because the worker skips
    paused accounts."""
    if not action.startswith("vinted"):
        return None
    if account_id:
        return account_id
    resolved = account_id_for_item(session, item)
    if action in _NEW_LISTING_ACTIONS and is_paused(session, resolved):
        fallback = default_account(session)
        if fallback is not None and fallback.enabled:
            return fallback.id
    return resolved


@router.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request, session: Session = Depends(get_session)):
    active = session.scalars(
        select(Job).where(Job.status.in_(("queued", "running")))
        .order_by(Job.created_at)).all()
    done = session.scalars(
        select(Job).where(Job.status.in_(("done", "failed")))
        .order_by(Job.finished_at.desc()).limit(30)).all()
    return templates.TemplateResponse(request, "queue.html", {
        "active": active, "done": done, "labels": jobs.ACTION_LABELS,
        "msg": request.query_params.get("msg", ""),
    })


@router.post("/queue/add")
def queue_add(request: Request, session: Session = Depends(get_session),
              item_id: int = Form(...), action: str = Form(...), next: str = Form(""),
              account_id: int = Form(0)):
    item = session.get(Item, item_id)
    added = jobs.enqueue(item_id, action, _vinted_account(session, action,
                                                          account_id, item)) \
        if item else False
    label = jobs.ACTION_LABELS.get(action, action)
    if request.headers.get("HX-Request"):
        # htmx button in an item row — swap in a badge, no page reload
        if item is None:
            return HTMLResponse('<span class="hint">item?</span>')
        return HTMLResponse(
            f'<a class="badge badge-queued" href="/queue" '
            f'title="{label} is in the job queue">queued</a>'
        )
    msg = (f"Queued: {label} for {item.sku}" if added
           else "Already queued" if item else "Item not found")
    from urllib.parse import quote
    dest = next or "/queue"
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg={quote(msg)}", status_code=303)


@router.post("/queue/add-bulk")
async def queue_add_bulk(request: Request, session: Session = Depends(get_session)):
    """Queue one action for many selected items (inventory bulk action).
    Skips items that can't take the action (already listed, no photos, etc.)."""
    from urllib.parse import quote

    from app.models import ItemStatus, ListingStatus, Platform
    form = await request.form()
    action = form.get("action", "")
    ids = [int(x) for x in form.getlist("item_ids") if str(x).isdigit()]
    dest = form.get("next") or "/"
    if action.startswith("price-drop"):
        # posted to the wrong endpoint (JS disabled?) — say so rather than
        # silently doing nothing
        sep = "&" if "?" in dest else "?"
        return RedirectResponse(f"{dest}{sep}error=" + quote(
            "Price drops post to /vinted/price-drop — reload the page and retry."),
            status_code=303)
    if action not in jobs.ACTION_LABELS or not ids:
        sep = "&" if "?" in dest else "?"
        return RedirectResponse(f"{dest}{sep}error=" + quote(
            "Pick an action and at least one item"), status_code=303)

    plat = Platform.EBAY if action.startswith("ebay") else Platform.VINTED
    # Relisting and updating act ON a live listing; listing/drafting create one.
    # Getting this backwards silently skipped every item.
    is_relist = action in ("vinted-relist", "vinted-update", "vinted-price")
    # which Vinted login the batch targets (0/blank = each item's own account)
    account_id = int(form.get("account_id") or 0)
    added = skipped = no_price = 0
    for item_id in ids:
        item = session.get(Item, item_id)
        if item is None or item.status == ItemStatus.SOLD or not item.photos:
            skipped += 1
            continue
        target = _vinted_account(session, action, account_id, item)
        # "live" means live on the account we'd be posting to: the same item can
        # legitimately be up on a second Vinted account.
        if plat == Platform.VINTED and not is_relist:
            live = any(l.platform == Platform.VINTED
                       and l.status == ListingStatus.ACTIVE
                       and l.account_id == target for l in item.listings)
        else:
            live = item.active_listing(plat) is not None
        # relist/update need an item that IS live on Vinted; listing needs one
        # that ISN'T
        if (is_relist and not live) or (not is_relist and live):
            skipped += 1
            continue
        # a £0 price is rejected by the platform — skip rather than queue a job
        # that's doomed to fail (a fresh listing needs a real price).
        if action != "vinted-relist" and item.effective_price(plat) <= 0:
            no_price += 1
            continue
        if jobs.enqueue(item_id, action, target):
            added += 1
        else:
            skipped += 1
    label = jobs.ACTION_LABELS.get(action, action)
    msg = f"Queued {label} for {added} item(s)"
    if no_price:
        msg += f", skipped {no_price} with no price (£0 — set a price first)"
    if skipped:
        msg += f", skipped {skipped}"
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg=" + quote(msg), status_code=303)


@router.post("/queue/{job_id}/cancel")
def queue_cancel(job_id: int, session: Session = Depends(get_session)):
    job = session.get(Job, job_id)
    if job is not None and job.status == "queued":
        session.delete(job)
        session.commit()
    return RedirectResponse("/queue", status_code=303)


@router.post("/queue/clear")
def queue_clear(session: Session = Depends(get_session)):
    for job in session.scalars(select(Job).where(Job.status == "queued")).all():
        session.delete(job)
    session.commit()
    return RedirectResponse("/queue?msg=Queue+cleared", status_code=303)
