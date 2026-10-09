"""Multiple Vinted logins, each with its own browser session.

One `VintedAccount` row = one Vinted login = one Chrome user-data-dir under
data/. Separate profile dirs mean separate cookies AND a separate browser
fingerprint, so the accounts are never driven through one shared session — the
same device and IP is fine (proven in practice), what matters is that a session
belongs to exactly one account.

Everything Vinted-facing takes an `AccountRef`: a frozen snapshot of the row,
safe to hand to a background thread (ORM objects aren't).

Inventory stays a single pool of items across every account — the account lives
on the *listing*, so one item can be live on whichever account(s) you posted it.
"""
import re
import shutil
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import paths
from app.db import session_scope
from app.models import (
    Item,
    ItemStatus,
    Listing,
    ListingStatus,
    Platform,
    VintedAccount,
    log_action,
    utcnow,
)

MAX_ACCOUNTS = 10  # a sane ceiling; the browser runs them one at a time anyway


class AccountError(Exception):
    """A rejected account edit (duplicate, last-remaining removal, …)."""


@dataclass(frozen=True)
class AccountRef:
    """Thread-safe snapshot of a VintedAccount (background tasks outlive the
    session the row was loaded in)."""
    id: int
    label: str
    profile_dir: str
    profile_url: str
    enabled: bool = True

    @classmethod
    def of(cls, account: VintedAccount) -> "AccountRef":
        return cls(id=account.id, label=account.label,
                   profile_dir=account.profile_dir,
                   profile_url=account.profile_url or "",
                   enabled=bool(account.enabled))

    @property
    def data_path(self):
        return paths.data_dir() / self.profile_dir

    @property
    def logged_in(self) -> bool:
        """Whether a browser session has been saved for this account yet."""
        path = self.data_path
        return path.exists() and any(path.iterdir())


# ---------- lookups ----------

def all_accounts(session: Session) -> list[VintedAccount]:
    return list(session.scalars(
        select(VintedAccount).order_by(VintedAccount.id)).all())


def enabled_accounts(session: Session) -> list[VintedAccount]:
    return [a for a in all_accounts(session) if a.enabled]


def is_paused(session: Session, account_id: int | None) -> bool:
    """True while an account is paused. Paused means the app does not touch
    that login at all — no scheduled import, no queued job, no manual action —
    until you turn it back on."""
    if not account_id:
        return False
    account = session.get(VintedAccount, account_id)
    return account is not None and not account.enabled


def default_account(session: Session) -> VintedAccount | None:
    """The account new listings go to: the flagged default, else the first —
    and never a PAUSED one while any account is running.

    Paused means the app doesn't touch that login, so resolving to it queues
    work the worker then skips for ever: the job sits "queued" with nothing on
    screen to say why. closed-account is still the flagged default and is blocked by
    Vinted, so every item with no Vinted history resolved to a dead account.

    With nothing enabled at all the flagged default is still returned — the
    pages need an account to describe, and every job is paused anyway."""
    enabled = enabled_accounts(session)
    if enabled:
        return next((a for a in enabled if a.is_default), enabled[0])
    accounts = all_accounts(session)
    if not accounts:
        return None
    return next((a for a in accounts if a.is_default), accounts[0])


def get_ref(session: Session, account_id: int | None) -> AccountRef | None:
    """Snapshot of one account by id; falls back to the default when the id is
    missing/unknown, so a stale form value can never drive the wrong account
    silently — it drives the default one."""
    account = session.get(VintedAccount, account_id) if account_id else None
    if account is None:
        account = default_account(session)
    return AccountRef.of(account) if account is not None else None


def default_ref(session: Session) -> AccountRef | None:
    account = default_account(session)
    return AccountRef.of(account) if account is not None else None


def ref_by_id(account_id: int | None) -> AccountRef | None:
    """get_ref() for callers that have no session of their own."""
    with session_scope() as s:
        return get_ref(s, account_id)


def account_id_for_item(session: Session, item) -> int | None:
    """Which account an item's Vinted actions belong on: the account of its live
    Vinted listing, else of its most recent Vinted listing (so a relist goes
    back to the account it sold on), else the default."""
    vinted = [l for l in item.listings if l.platform == Platform.VINTED and l.account_id]
    live = [l for l in vinted if l.status == ListingStatus.ACTIVE]
    for pool in (live, vinted):
        if pool:
            return sorted(pool, key=lambda l: l.id)[-1].account_id
    account = default_account(session)
    return account.id if account is not None else None


def ref_for_item(session: Session, item) -> AccountRef | None:
    return get_ref(session, account_id_for_item(session, item))


def touch(account_id: int | None) -> None:
    """Record that an account was just driven (shown on the accounts page)."""
    if not account_id:
        return
    with session_scope() as s:
        account = s.get(VintedAccount, account_id)
        if account is not None:
            account.last_used_at = utcnow()


# ---------- management ----------

def _slug(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")
    return slug[:40] or "account"


def _unique_profile_dir(session: Session, label: str) -> str:
    """A fresh, collision-free folder name for a new account's browser profile.
    Also avoids any directory that already exists under data/, so a new account
    can never inherit another login's cookies."""
    taken = {a.profile_dir for a in all_accounts(session)}
    base = f"browser_profile_{_slug(label)}"
    candidate, n = base, 2
    while candidate in taken or (paths.data_dir() / candidate).exists():
        candidate = f"{base}_{n}"
        n += 1
    return candidate[:80]


def add_account(session: Session, label: str, profile_url: str = "") -> VintedAccount:
    label = (label or "").strip()[:60]
    if not label:
        raise AccountError("Give the account a name (e.g. the Vinted username).")
    existing = all_accounts(session)
    if len(existing) >= MAX_ACCOUNTS:
        raise AccountError(f"That's the maximum of {MAX_ACCOUNTS} Vinted accounts.")
    if any(a.label.lower() == label.lower() for a in existing):
        raise AccountError(f"There's already an account called “{label}”.")
    profile_url = _clean_profile_url(profile_url)
    if profile_url and any(a.profile_url == profile_url for a in existing):
        raise AccountError("Another account already uses that profile URL.")
    account = VintedAccount(
        label=label,
        profile_dir=_unique_profile_dir(session, label),
        profile_url=profile_url,
        enabled=True,
        is_default=not existing,  # the very first account is the default
    )
    session.add(account)
    session.flush()
    return account


def update_account(session: Session, account_id: int, *, label: str | None = None,
                   profile_url: str | None = None,
                   enabled: bool | None = None) -> VintedAccount:
    account = session.get(VintedAccount, account_id)
    if account is None:
        raise AccountError("Account not found.")
    others = [a for a in all_accounts(session) if a.id != account.id]
    # validate everything BEFORE touching the row, so a rejected edit leaves the
    # account exactly as it was rather than half-applied
    if label is not None:
        label = label.strip()[:60]
        if not label:
            raise AccountError("The account needs a name.")
        if any(a.label.lower() == label.lower() for a in others):
            raise AccountError(f"There's already an account called “{label}”.")
    cleaned = None
    if profile_url is not None:
        cleaned = _clean_profile_url(profile_url)
        if cleaned and any(a.profile_url == cleaned for a in others):
            raise AccountError("Another account already uses that profile URL.")

    if label is not None:
        account.label = label
    if profile_url is not None:
        account.profile_url = cleaned
    if enabled is not None:
        account.enabled = bool(enabled)
    return account


def set_default(session: Session, account_id: int) -> VintedAccount:
    account = session.get(VintedAccount, account_id)
    if account is None:
        raise AccountError("Account not found.")
    for other in all_accounts(session):
        other.is_default = other.id == account.id
    return account


def remove_account(session: Session, account_id: int, wipe_profile: bool = False,
                   end_listings: bool = False) -> str:
    """Remove an account.

    Its items and listings are KEPT (they just lose the account tag) so the
    inventory and sales history stay intact. Options:
      - `end_listings`: also mark its still-live Vinted listings ended locally,
        so the inventory stops claiming they're up on an account that's gone.
        Nothing is touched on Vinted itself.
      - `wipe_profile`: delete the saved browser session from disk, which logs
        that account out for good.

    Removing the last account is allowed — the app then has no Vinted login and
    says so until you add one; it never falls back to a stale profile."""
    account = session.get(VintedAccount, account_id)
    if account is None:
        raise AccountError("Account not found.")
    label, profile_dir, was_default = account.label, account.profile_dir, account.is_default

    # Detach its listings explicitly: SQLite only applies ON DELETE SET NULL to
    # rows currently loaded/enforced, and we want this deterministic.
    for listing in session.scalars(select(Listing).where(
            Listing.account_id == account.id)).all():
        if end_listings and listing.status == ListingStatus.ACTIVE:
            listing.status = ListingStatus.ENDED
            listing.ended_at = utcnow()
            item = session.get(Item, listing.item_id)
            if item is not None:
                item.sync_vinted_flags()
            if item is not None and item.status == ItemStatus.LISTED and not any(
                l.id != listing.id and l.status == ListingStatus.ACTIVE
                for l in item.listings
            ):
                item.transition_to(ItemStatus.UNLISTED)
            log_action(session, "vinted.account_removed_listing",
                       sku=item.sku if item is not None else "", platform="vinted",
                       detail=f"{label} removed — listing "
                              f"{listing.platform_listing_id} ended locally")
        listing.account_id = None
    session.delete(account)
    session.flush()
    if was_default:
        remaining = all_accounts(session)
        if remaining:
            set_default(session, remaining[0].id)

    if wipe_profile:
        path = paths.data_dir() / profile_dir
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    return label


def _clean_profile_url(raw: str) -> str:
    """Normalise whatever the user pastes (full URL, or just the member id)."""
    value = (raw or "").strip()
    if not value:
        return ""
    if value.isdigit():
        return f"https://www.vinted.co.uk/member/{value}"
    m = re.search(r"/member/(\d+)", value)
    if m:
        host = "www.vinted.co.uk"
        host_match = re.search(r"https?://([^/]+)", value)
        if host_match:
            host = host_match.group(1)
        return f"https://{host}/member/{m.group(1)}"
    return value[:200]


# ---------- first-run migration ----------

SEED_MARKER = ".accounts_seeded"


def bootstrap_accounts() -> None:
    """Called from init_db(). Seeds the FIRST account from the old
    single-account config.yaml values (`vinted.profile_dir` /
    `vinted.profile_url`) so an existing install keeps using the exact same
    browser profile it always had, then backfills existing Vinted listings onto
    it.

    This happens exactly once, tracked by a marker file: once you've managed
    accounts in the UI, deleting them all must leave you with none — not
    resurrect the seed account from a config value you've moved on from."""
    from app.config import vinted_profile_dir_name, vinted_profile_url

    marker = paths.data_dir() / SEED_MARKER
    with session_scope() as s:
        accounts = all_accounts(s)
        seeded = not accounts and not marker.exists()
        if seeded:
            profile_dir = vinted_profile_dir_name()
            url = vinted_profile_url()
            label = ""
            m = re.search(r"/member/(\d+)", url)
            if m:
                label = f"Vinted {m.group(1)}"
            s.add(VintedAccount(
                label=label or "Vinted",
                profile_dir=profile_dir,
                profile_url=url,
                enabled=True,
                is_default=True,
            ))
            s.flush()
            accounts = all_accounts(s)
        if accounts and not any(a.is_default for a in accounts):
            accounts[0].is_default = True

        # Vinted listings from before multi-account belong to that first account.
        # Only on the seeding run: later, an untagged listing means its account
        # was removed, and re-adopting it would hand it to the wrong login.
        primary = default_account(s)
        if seeded and primary is not None:
            for listing in s.scalars(select(Listing).where(
                Listing.platform == Platform.VINTED,
                Listing.account_id.is_(None),
            )).all():
                listing.account_id = primary.id

    if not marker.exists():
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                "Vinted accounts are managed in the app (/accounts). This file "
                "marks that the one-time seed from config.yaml has run — delete "
                "it only if you want that seeding to happen again.\n",
                encoding="utf-8")
        except OSError:
            pass  # marker is an optimisation, not a correctness requirement
