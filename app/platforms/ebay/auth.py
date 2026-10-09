"""eBay OAuth 2.0: authorization-code grant for the user token, client-credentials
for app-level calls (Taxonomy). Tokens persist in data/ebay_tokens.json;
EBAY_REFRESH_TOKEN in .env is used as a fallback seed.

The store holds one slot per SELLER account. The developer keyset in config is
the application; which seller it acts for is decided by the user token, so one
keyset serves several accounts. The app token (client credentials) is genuinely
application-level and stays shared.

    {"version": 2,
     "default": "ebay-seller-b",
     "accounts": {"ebay-seller-b": {...}, "ebay_seller_a": {...}},
     "app_token": "...", "app_token_expires_at": 0}
"""
import base64
import json
import os
import time
from urllib.parse import quote, urlencode

import httpx

from app import paths
from app.config import EbaySettings

ENVIRONMENTS = {
    "sandbox": {
        "auth_base": "https://auth.sandbox.ebay.com",
        "api_base": "https://api.sandbox.ebay.com",
    },
    "production": {
        "auth_base": "https://auth.ebay.com",
        "api_base": "https://api.ebay.com",
    },
}

USER_SCOPES = [
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
    "https://api.ebay.com/oauth/api_scope/sell.account",
    "https://api.ebay.com/oauth/api_scope/sell.marketing",  # Promoted Listings
]
APP_SCOPE = "https://api.ebay.com/oauth/api_scope"


class EbayAuthError(Exception):
    pass


def token_store_path():
    return paths.data_dir() / "ebay_tokens.json"


# The slot a freshly exchanged token lands in before we have asked eBay which
# account it belongs to (see EbayAuth.adopt_account).
PENDING = "(connecting)"


def _read_store() -> dict:
    path = token_store_path()
    if not path.exists():
        return {"version": 2, "default": "", "accounts": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"version": 2, "default": "", "accounts": {}}
    if raw.get("accounts") is not None:
        raw.setdefault("default", "")
        return raw
    # v1: one flat token dict. Keep it, as the account we can't name yet.
    slot = {k: v for k, v in raw.items() if not k.startswith("app_token")}
    store = {"version": 2, "default": "", "accounts": {}}
    for key in ("app_token", "app_token_expires_at"):
        if key in raw:
            store[key] = raw[key]
    if slot.get("refresh_token"):
        label = raw.get("account") or "eBay account"
        store["accounts"][label] = slot
        store["default"] = label
    return store


def _write_store(store: dict) -> None:
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    token_store_path().write_text(json.dumps(store, indent=2), encoding="utf-8")


def stored_accounts() -> list[str]:
    """Connected seller accounts, default first."""
    store = _read_store()
    names = sorted(store.get("accounts", {}))
    default = store.get("default")
    if default in names:
        names.remove(default)
        names.insert(0, default)
    return [n for n in names if n != PENDING]


def default_account() -> str:
    store = _read_store()
    if store.get("default") in store.get("accounts", {}):
        return store["default"]
    names = stored_accounts()
    return names[0] if names else ""


def set_default_account(label: str) -> bool:
    store = _read_store()
    if label not in store.get("accounts", {}):
        return False
    store["default"] = label
    _write_store(store)
    return True


def forget_account(label: str) -> bool:
    """Drop one account's tokens. The listings it made are left alone - they
    still exist on eBay, and their seller_account records whose they are."""
    store = _read_store()
    if label not in store.get("accounts", {}):
        return False
    del store["accounts"][label]
    if store.get("default") == label:
        remaining = [n for n in sorted(store["accounts"]) if n != PENDING]
        store["default"] = remaining[0] if remaining else ""
    _write_store(store)
    return True


class EbayAuth:
    def __init__(self, settings: EbaySettings, account: str = "",
                 transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.urls = ENVIRONMENTS[settings.environment]
        self._client = httpx.Client(transport=transport, timeout=30)
        self.account = account or default_account()
        self._tokens = self._load_tokens()

    # ---------- token persistence ----------

    def _load_tokens(self) -> dict:
        """This account's slot. The app token is shared, so it reads through."""
        store = _read_store()
        slot = dict(store.get("accounts", {}).get(self.account, {}))
        for key in ("app_token", "app_token_expires_at"):
            if key in store:
                slot.setdefault(key, store[key])
        return slot

    def _save_tokens(self) -> None:
        store = _read_store()
        slot = {k: v for k, v in self._tokens.items() if not k.startswith("app_token")}
        for key in ("app_token", "app_token_expires_at"):
            if key in self._tokens:
                store[key] = self._tokens[key]
        if slot:
            store.setdefault("accounts", {})[self.account or PENDING] = slot
            if not store.get("default") or store["default"] == PENDING:
                store["default"] = self.account or PENDING
        _write_store(store)

    def adopt_account(self, label: str) -> None:
        """Name the account a just-exchanged token belongs to.

        The consent flow doesn't tell us who authorised it, so the token lands
        in a pending slot and is moved here once eBay has been asked."""
        store = _read_store()
        accounts = store.setdefault("accounts", {})
        slot = accounts.pop(self.account or PENDING, None) or accounts.pop(PENDING, None)
        if slot is None:
            return
        accounts[label] = slot
        if not store.get("default") or store["default"] in ("", PENDING, self.account):
            store["default"] = label
        _write_store(store)
        self.account = label

    @property
    def refresh_token(self) -> str:
        stored = self._tokens.get("refresh_token")
        if stored:
            return stored
        # the .env seed only stands in for the first, unnamed account
        return "" if stored_accounts() else os.environ.get("EBAY_REFRESH_TOKEN", "")

    @property
    def connected(self) -> bool:
        return bool(self.refresh_token)

    # ---------- consent flow ----------

    def consent_url(self) -> str:
        params = urlencode({
            "client_id": self.settings.client_id,
            "redirect_uri": self.settings.redirect_uri,
            "response_type": "code",
            "scope": " ".join(USER_SCOPES),
        }, quote_via=quote)
        return f"{self.urls['auth_base']}/oauth2/authorize?{params}"

    def exchange_code(self, code: str) -> None:
        data = self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.settings.redirect_uri,
        })
        now = time.time()
        # Consent doesn't say who granted it, and it may well be a different
        # seller from the one this object was bound to - park the token until
        # adopt_account() names it, rather than writing over an account's slot.
        self.account = PENDING
        self._tokens = {
            "refresh_token": data["refresh_token"],
            "refresh_token_expires_at": now + data.get("refresh_token_expires_in", 0),
            "access_token": data["access_token"],
            "access_token_expires_at": now + data.get("expires_in", 7200) - 60,
        }
        self._save_tokens()

    # ---------- access tokens ----------

    def access_token(self) -> str:
        """User access token, refreshed automatically."""
        if self._tokens.get("access_token") and time.time() < self._tokens.get(
            "access_token_expires_at", 0
        ):
            return self._tokens["access_token"]
        if not self.refresh_token:
            raise EbayAuthError("Not connected to eBay — complete the OAuth consent first")
        data = self._token_request({
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "scope": " ".join(USER_SCOPES),
        })
        self._tokens.setdefault("refresh_token", self.refresh_token)
        self._tokens["access_token"] = data["access_token"]
        self._tokens["access_token_expires_at"] = time.time() + data.get("expires_in", 7200) - 60
        self._save_tokens()
        return data["access_token"]

    def app_token(self) -> str:
        """Application token (client credentials) for Taxonomy API."""
        if self._tokens.get("app_token") and time.time() < self._tokens.get(
            "app_token_expires_at", 0
        ):
            return self._tokens["app_token"]
        data = self._token_request({
            "grant_type": "client_credentials",
            "scope": APP_SCOPE,
        })
        self._tokens["app_token"] = data["access_token"]
        self._tokens["app_token_expires_at"] = time.time() + data.get("expires_in", 7200) - 60
        self._save_tokens()
        return data["access_token"]

    def _token_request(self, form: dict) -> dict:
        basic = base64.b64encode(
            f"{self.settings.client_id}:{self.settings.client_secret}".encode()
        ).decode()
        resp = self._client.post(
            f"{self.urls['api_base']}/identity/v1/oauth2/token",
            data=form,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code != 200:
            raise EbayAuthError(f"Token request failed ({resp.status_code}): {resp.text[:500]}")
        return resp.json()
