"""Config loading: secrets from .env, behaviour from config.yaml."""
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache

import yaml
from dotenv import load_dotenv

from app.paths import PROJECT_ROOT

load_dotenv(PROJECT_ROOT / ".env")


@lru_cache
def load_yaml() -> dict:
    path = PROJECT_ROOT / "config.yaml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_yaml_live() -> dict:
    """config.yaml read fresh, bypassing the lru_cache.

    For the pacing/limit values — the queue gap, the hourly action cap, the
    in-task delays. They're the settings you actually sit and tune, and the app
    runs for days at a time, so a cached copy from startup means an edit looks
    like it did nothing. Same reasoning as vinted_paused_until() below; the
    file is a few KB and this is read a handful of times a minute at most."""
    path = PROJECT_ROOT / "config.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return load_yaml()  # unreadable/mid-save — fall back to the cached copy


def vinted_paused_until() -> date | None:
    """The `vinted.paused_until` date (YYYY-MM-DD), or None if unset/invalid.

    While today is before this date, ALL Vinted activity is halted: scheduler
    sale-polls, wardrobe imports and auto-relists, queued vinted-* jobs, and any
    browser session. Use it to sit out a suspension. Reading the raw file (not
    the lru_cached load_yaml) so a hand-edit takes effect without a restart."""
    path = PROJECT_ROOT / "config.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("vinted", {}).get("paused_until")
    except (OSError, yaml.YAMLError):
        return None
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        return None


def vinted_paused() -> bool:
    """True while a `vinted.paused_until` date is set and still in the future."""
    until = vinted_paused_until()
    return until is not None and datetime.now(timezone.utc).date() < until


def vinted_require_nordvpn() -> bool:
    """True while `vinted.require_nordvpn` is set: refuse to open the Vinted
    browser unless the machine's egress IP is a NordVPN server (fail-closed).

    Use it when driving an account that must only ever be touched over the VPN.
    Reading the raw file (not the lru_cached load_yaml) so a hand-edit takes
    effect without a restart, matching vinted_paused_until()."""
    path = PROJECT_ROOT / "config.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("vinted", {}).get("require_nordvpn")
    except (OSError, yaml.YAMLError):
        return False
    return bool(raw)


def vinted_refuse_on_vpn() -> bool:
    """True while `vinted.refuse_on_vpn` is set: refuse to open the Vinted
    browser while traffic egresses through ANY VPN tunnel (fail-closed).

    The inverse of require_nordvpn, and for the opposite situation: accounts
    that have only ever been driven from the home connection. Appearing from a
    shared VPN exit is the pattern that reads as evasion, so a VPN switched on
    for something else entirely must not quietly take Vinted with it.

    Read from the raw file (not the lru_cached load_yaml) so switching it takes
    effect without a restart, matching the other live guards."""
    path = PROJECT_ROOT / "config.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("vinted", {}).get("refuse_on_vpn")
    except (OSError, yaml.YAMLError):
        return False
    return bool(raw)


def vinted_profile_url() -> str:
    """The `vinted.profile_url` (the seller's own Vinted profile page), or "" to
    auto-detect from the logged-in header avatar. Read from the raw file (not the
    lru_cached load_yaml) so an edit takes effect WITHOUT restarting — a stale
    cache here would send the app at whatever account the value used to name,
    which must never happen after switching accounts."""
    path = PROJECT_ROOT / "config.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("vinted", {}).get("profile_url")
    except (OSError, yaml.YAMLError):
        return ""
    return str(raw or "").strip()


def vinted_profile_dir_name() -> str:
    """Bare directory name (under data/) for the Vinted browser profile. Lets a
    different account use a fully separate profile. Any path separators are
    stripped so the value can't escape data/. Defaults to 'browser_profile'."""
    raw = (load_yaml().get("vinted", {}) or {}).get("profile_dir")
    name = str(raw or "browser_profile").strip().replace("\\", "/").split("/")[-1]
    return name or "browser_profile"


@dataclass
class EbaySettings:
    client_id: str
    client_secret: str
    redirect_uri: str  # eBay "RuName"
    environment: str = "sandbox"
    marketplace_id: str = "EBAY_GB"
    fulfillment_policy_id: str = ""
    payment_policy_id: str = ""
    return_policy_id: str = ""
    merchant_location_key: str = "HOME"
    location_postcode: str = ""
    location_country: str = "GB"
    promote: bool = False
    promote_ad_rate: float = 2.0  # Promoted Listings ad rate, percent
    best_offer: bool = True       # allow buyers to make offers

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


def ebay_settings() -> EbaySettings:
    cfg = load_yaml().get("ebay", {}) or {}
    loc = cfg.get("location", {}) or {}
    return EbaySettings(
        client_id=os.environ.get("EBAY_CLIENT_ID", ""),
        client_secret=os.environ.get("EBAY_CLIENT_SECRET", ""),
        redirect_uri=os.environ.get("EBAY_REDIRECT_URI", ""),
        environment=cfg.get("environment", "sandbox"),
        marketplace_id=cfg.get("marketplace_id", "EBAY_GB"),
        fulfillment_policy_id=str(cfg.get("fulfillment_policy_id") or ""),
        payment_policy_id=str(cfg.get("payment_policy_id") or ""),
        return_policy_id=str(cfg.get("return_policy_id") or ""),
        merchant_location_key=cfg.get("merchant_location_key", "HOME"),
        location_postcode=str(loc.get("postcode") or ""),
        location_country=loc.get("country", "GB"),
        promote=bool(cfg.get("promote", False)),
        promote_ad_rate=float(cfg.get("promote_ad_rate", 2.0)),
        best_offer=bool(cfg.get("best_offer", True)),
    )
