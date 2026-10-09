"""Pluggable notifications: console always, plus Discord via webhook if set.

Secret webhook URL comes from DISCORD_WEBHOOK_URL in .env (gitignored); the
on/off switch lives in config.yaml (notifications.discord).
"""
import os
from abc import ABC, abstractmethod


class Notifier(ABC):
    @abstractmethod
    def send(self, message: str) -> None: ...


def _safe_print(message: str) -> None:
    """Console print that never raises — the Windows console is often cp1252 and
    chokes on emoji, and a logging hiccup must never break sale handling."""
    try:
        print(f"[crosslister] {message}")
    except Exception:
        try:
            enc = (getattr(__import__("sys").stdout, "encoding", None) or "ascii")
            print(f"[crosslister] {message}".encode(enc, "replace").decode(enc, "replace"))
        except Exception:
            pass


class ConsoleNotifier(Notifier):
    def send(self, message: str) -> None:
        _safe_print(message)


class DiscordNotifier(Notifier):
    """Posts to a Discord channel webhook. Also echoes to the console. Nothing
    here raises — a missed/failed notification must not break sale handling."""

    def __init__(self, webhook_url: str, also_console: bool = True) -> None:
        self.webhook_url = webhook_url
        self.also_console = also_console

    def send(self, message: str) -> None:
        if self.also_console:
            _safe_print(message)
        try:
            import httpx

            httpx.post(self.webhook_url, json={"content": message[:1900]}, timeout=10)
        except Exception as exc:  # noqa: BLE001 — best-effort
            _safe_print(f"Discord notify failed: {exc}")


def get_notifier() -> Notifier:
    # Kill switch for tests/dev — never post externally when set.
    if os.environ.get("CROSSLISTER_NO_WORKER"):
        return ConsoleNotifier()
    # importing app.config runs load_dotenv(.env), so the webhook secret is
    # available even if nothing else imported config yet.
    from app.config import load_yaml

    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if url:
        notif = load_yaml().get("notifications", {}) or {}
        if notif.get("discord", True):
            return DiscordNotifier(url)
    return ConsoleNotifier()
