import os

from fastapi.templating import Jinja2Templates

from app.models import CONDITION_LABELS, Condition, ItemStatus, Platform
from app.paths import PROJECT_ROOT


def static_version(path: str = "style.css") -> str:
    """mtime of a static file, for cache-busting (?v=...) so browsers pick up
    CSS changes instead of serving a stale cached copy."""
    try:
        return str(int(os.path.getmtime(PROJECT_ROOT / "app" / "static" / path)))
    except OSError:
        return "1"


def time_ago(dt) -> str:
    """Friendly relative time for a stored (UTC, naive) datetime."""
    if dt is None:
        return "never"
    from datetime import datetime, timezone
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 45:
        return "just now"
    if secs < 3600:
        m = round(secs / 60)
        return f"{m} min ago"
    if secs < 86400:
        h = round(secs / 3600)
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = round(secs / 86400)
    if d < 30:
        return f"{d} day{'s' if d != 1 else ''} ago"
    return dt.strftime("%d %b %Y")


def ai_configured() -> bool:
    from app import ai_listing
    return ai_listing.is_configured()


def ai_manual_prompt() -> str:
    from app import ai_listing
    return ai_listing.MANUAL_PROMPT


def vinted_account_options() -> list:
    """[(id, label)] for the Vinted account pickers in the UI (list-on, bulk
    actions, inventory filter)."""
    from app.accounts import all_accounts
    from app.db import session_scope
    with session_scope() as s:
        return [(a.id, a.label) for a in all_accounts(s)]


def vinted_target_account(item_id: int) -> str:
    """Label of the account an inline '+ list'/'+ draft' would post this item
    to: its own account (from a live/last Vinted listing), else the default.
    Those buttons carry no picker, so the row says where they'd go."""
    from app.accounts import account_id_for_item, get_ref
    from app.db import session_scope
    from app.models import Item
    with session_scope() as s:
        item = s.get(Item, item_id)
        if item is None:
            return ""
        ref = get_ref(s, account_id_for_item(s, item))
        return ref.label if ref else ""


def queued_actions(item_id: int) -> set:
    """Actions currently queued/running for this item, so rows can show a
    'queued' badge instead of the +list/+draft buttons."""
    from sqlalchemy import select
    from app.db import session_scope
    from app.models import Job
    with session_scope() as s:
        return set(s.scalars(select(Job.action).where(
            Job.item_id == item_id, Job.status.in_(("queued", "running")))).all())


templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))
templates.env.globals.update(
    ItemStatus=ItemStatus,
    Condition=Condition,
    Platform=Platform,
    CONDITION_LABELS=CONDITION_LABELS,
    static_version=static_version,
    ai_configured=ai_configured,
    ai_manual_prompt=ai_manual_prompt,
    time_ago=time_ago,
    queued_actions=queued_actions,
    vinted_account_options=vinted_account_options,
    vinted_target_account=vinted_target_account,
)
