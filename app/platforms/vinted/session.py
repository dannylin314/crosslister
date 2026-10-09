"""Browser session management for Vinted.

Risk posture (deliberate):
- ALWAYS headed (a visible window) — headless is the #1 bot-detection signal.
- Persistent profile in data/browser_profile/ so it's the same "browser" every
  time, with your real cookies from a manual login.
- Prefers installed Google Chrome over bundled Chromium (better fingerprint).
- One browser at a time (module lock); every task screenshots on failure.
- On CAPTCHA / bot-wall / logged-out: stop immediately, never retry.
"""
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page, sync_playwright

from app import paths
from app.platforms.vinted import selectors as S

_BROWSER_LOCK = threading.Lock()


class VintedPaused(Exception):
    pass


class VintedBusy(Exception):
    pass


class VintedBlocked(Exception):
    pass


class VintedNotLoggedIn(Exception):
    pass


class VintedNoVpn(Exception):
    pass


# Asks Windows to do a real routing-table lookup for a public IP and report the
# interface traffic would actually leave by. This transparently handles
# NordLynx's split 0.0.0.0/1 + 128.0.0.0/1 routes (a plain default-route metric
# check misses them) and covers both NordLynx (WireGuard) and TAP-NordVPN
# (OpenVPN) modes by matching "Nord" in the adapter name or description. When
# NordVPN disconnects it tears these routes down, so the lookup falls back to the
# real NIC and the check fails. No external API — dodges NordVPN's Cloudflare
# wall and the deprecated api.nordvpn.com/vpn/check endpoint.
_NORDVPN_ROUTE_PROBE = r"""
$ErrorActionPreference = 'Stop'
try {
    $r = Find-NetRoute -RemoteIPAddress 1.1.1.1
    $if = Get-NetAdapter -InterfaceIndex $r[0].InterfaceIndex
    $isNord = ($if.Name -match 'Nord') -or ($if.InterfaceDescription -match 'Nord')
    if ($isNord) { "NORDVPN_EGRESS=1|$($if.Name)" } else { "NORDVPN_EGRESS=0|$($if.Name)" }
} catch {
    "NORDVPN_EGRESS=ERR|$($_.Exception.Message)"
}
""".strip()


def assert_nordvpn_on() -> None:
    """Fail-closed VPN guard. When `vinted.require_nordvpn` is set, confirm the
    machine's internet traffic actually egresses through the NordVPN tunnel
    before allowing any Vinted access.

    Anything other than a confirmed Nord egress — VPN off, tunnel down, a
    non-Windows host, PowerShell missing, a timeout, or an unparseable result —
    refuses. We never touch Vinted on an unconfirmed VPN."""
    import subprocess

    from app.config import vinted_require_nordvpn
    if not vinted_require_nordvpn():
        return

    def _refuse(reason: str) -> None:
        raise VintedNoVpn(
            f"Refusing to open Vinted — {reason}. Connect NordVPN and retry, or "
            f"unset vinted.require_nordvpn in config.yaml to disable this guard."
        )

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             _NORDVPN_ROUTE_PROBE],
            capture_output=True, text=True, timeout=15,
        )
    except FileNotFoundError:
        _refuse("could not run the VPN check (PowerShell not found — this guard "
                "is Windows-only)")
        return
    except subprocess.TimeoutExpired:
        _refuse("the VPN check timed out (could not confirm NordVPN is on)")
        return

    out = (proc.stdout or "") + (proc.stderr or "")
    if "NORDVPN_EGRESS=1" in out:
        return  # traffic egresses via a Nord interface — allowed
    if "NORDVPN_EGRESS=0" in out:
        alias = out.split("NORDVPN_EGRESS=0|", 1)[1].splitlines()[0].strip()
        _refuse(f"NordVPN is not connected — internet traffic is going out via "
                f"'{alias}', not NordVPN")
    _refuse("could not confirm NordVPN is on (VPN check returned no clear result)")


# The same routing-table lookup, but reporting the interface so ANY tunnel can
# be recognised — not just Nord. Names/descriptions are what Windows exposes;
# real VPN adapters are virtual NICs and say so.
_EGRESS_PROBE = r"""
$ErrorActionPreference = 'Stop'
try {
    $r = Find-NetRoute -RemoteIPAddress 1.1.1.1
    $if = Get-NetAdapter -InterfaceIndex $r[0].InterfaceIndex
    "EGRESS=$($if.Name)|$($if.InterfaceDescription)"
} catch {
    "EGRESS=ERR|$($_.Exception.Message)"
}
""".strip()

# Substrings that mark a virtual tunnel adapter. Deliberately broad: a false
# "that's a VPN" costs a paused sweep, a false "that's your home line" costs an
# account.
_VPN_MARKERS = (
    "nord", "wireguard", "wintun", "openvpn", "tap-windows", "tap adapter",
    "mullvad", "expressvpn", "protonvpn", "surfshark", "cyberghost",
    "private internet access", "tunnelbear", "windscribe", "hotspot shield",
    "zerotier", "tailscale", "wg-", "vpn",
)


def looks_like_vpn(name: str, description: str = "") -> bool:
    """Does this network adapter look like a VPN tunnel?"""
    haystack = f"{name} {description}".lower()
    return any(marker in haystack for marker in _VPN_MARKERS)


def assert_no_vpn() -> None:
    """Fail-closed guard for the opposite case to assert_nordvpn_on().

    When `vinted.refuse_on_vpn` is set, refuse to open Vinted while traffic
    egresses through any VPN tunnel. These accounts have only ever been driven
    from the home connection; a VPN switched on for something else entirely
    must not quietly take Vinted with it.

    Fail-closed, like its sibling: VPN confirmed on, a probe that errors, a
    timeout, a non-Windows host or PowerShell missing all refuse. Only a
    confirmed ordinary egress allows the browser to open."""
    import subprocess

    from app.config import vinted_refuse_on_vpn, vinted_require_nordvpn
    if not vinted_refuse_on_vpn():
        return
    if vinted_require_nordvpn():
        raise VintedNoVpn(
            "config.yaml sets BOTH vinted.require_nordvpn and "
            "vinted.refuse_on_vpn — one demands the VPN, the other forbids it. "
            "Refusing to open Vinted until one of them is unset.")

    def _refuse(reason: str) -> None:
        raise VintedNoVpn(
            f"Refusing to open Vinted — {reason}. Disconnect the VPN and retry, "
            f"or unset vinted.refuse_on_vpn in config.yaml to disable this guard.")

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             _EGRESS_PROBE],
            capture_output=True, text=True, timeout=15,
        )
    except FileNotFoundError:
        _refuse("could not run the VPN check (PowerShell not found — this guard "
                "is Windows-only)")
        return
    except subprocess.TimeoutExpired:
        _refuse("the VPN check timed out (could not confirm how traffic leaves)")
        return

    out = (proc.stdout or "") + (proc.stderr or "")
    if "EGRESS=" not in out or "EGRESS=ERR" in out:
        _refuse("could not work out which adapter traffic leaves by")
        return
    detail = out.split("EGRESS=", 1)[1].splitlines()[0].strip()
    name, _, description = detail.partition("|")
    if looks_like_vpn(name, description):
        _refuse(f"traffic is going out through '{name.strip()}', which looks "
                f"like a VPN tunnel")


def profile_dir(name: str = ""):
    """The Chrome user-data-dir for a Vinted account.

    Every account has its OWN directory, so each one is a fully separate browser
    session — its own cookies and its own fingerprint — never a shared login.
    `name` is the account's profile_dir; blank falls back to the config.yaml
    default (used before any account row exists). Path separators are stripped
    so the value can't escape data/."""
    from app.config import vinted_profile_dir_name
    clean = str(name or "").strip().replace("\\", "/").split("/")[-1]
    d = paths.data_dir() / (clean or vinted_profile_dir_name())
    d.mkdir(parents=True, exist_ok=True)
    return d


def screenshots_dir():
    d = paths.logs_dir() / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_screenshot(page: Page, label: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = screenshots_dir() / f"{stamp}_{label}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
    except Exception:
        # A screenshot is a diagnostic. It must never be the reason a job dies,
        # whatever the page (or the object standing in for one) can't do.
        return ""
    return str(path)


@contextmanager
def vinted_browser(profile: str = ""):
    """Yields (context, page) for one account's browser session.

    `profile` is that account's profile_dir (blank = the config default). Only
    ONE browser runs at a time across all accounts — the lock is deliberate:
    two visible Chrome windows driving Vinted from the same IP at once is
    exactly the pattern that gets noticed. Raises VintedBusy if another task
    holds the browser, or VintedPaused while a suspension pause is in effect."""
    from app.config import vinted_paused, vinted_paused_until
    if vinted_paused():
        raise VintedPaused(
            f"Vinted activity is paused until {vinted_paused_until()} "
            f"(config.yaml → vinted.paused_until). Refusing to open the browser.")
    assert_nordvpn_on()  # fail-closed: no Vinted access unless NordVPN confirms
    assert_no_vpn()      # ...and none at all while a VPN is carrying traffic
    if not _BROWSER_LOCK.acquire(blocking=False):
        raise VintedBusy("Another Vinted browser task is already running")
    try:
        with sync_playwright() as p:
            launch_kwargs = dict(
                user_data_dir=str(profile_dir(profile)),
                headless=False,
                viewport=None,  # real window size, not the automation default
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                context = p.chromium.launch_persistent_context(
                    channel="chrome", **launch_kwargs
                )
            except PlaywrightError:
                context = p.chromium.launch_persistent_context(**launch_kwargs)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                yield context, page
            finally:
                try:
                    context.close()
                except Exception:
                    pass  # window already closed / driver pipe broke (EPIPE) — fine
    finally:
        _BROWSER_LOCK.release()


def _any_visible(page: Page, selectors: list[str]) -> bool:
    for sel in selectors:
        try:
            if page.locator(sel).first.is_visible(timeout=1500):
                return True
        except PlaywrightError:
            continue
    return False


def assert_not_blocked(page: Page) -> None:
    """Raise (after a screenshot) if we hit DataDome / a CAPTCHA / a
    rate-limit page. Never retry past this."""
    from app.platforms.vinted.util import looks_like_block_text

    title, body = "", ""
    try:
        title = page.title() or ""
    except PlaywrightError:
        pass
    try:
        # Block pages are near-empty; real pages are huge. Only sniff the top.
        body = page.evaluate("() => (document.body?.innerText || '').slice(0, 3000)")
    except PlaywrightError:
        pass
    body_is_blockish = looks_like_block_text(body) and len(body.strip()) < 600
    if (looks_like_block_text(title) or body_is_blockish
            or _any_visible(page, S.BLOCKED_MARKERS)):
        shot = save_screenshot(page, "blocked")
        raise VintedBlocked(
            f"Vinted showed a verification/CAPTCHA page — stopping immediately. "
            f"Complete it manually in a normal browser, wait a while, then retry. "
            f"Screenshot: {shot}"
        )


def on_error_page(page: Page) -> bool:
    """Is Vinted showing its generic failure card rather than a real page?

    Any failure to ask the question answers "no". This is a resilience helper:
    it must never be the reason a flow breaks, and "I could not tell" is not
    evidence of a broken page."""
    try:
        return bool(page.evaluate(S.ERROR_PAGE_JS))
    except Exception:
        return False


# What the card's own button says, most specific first.
_ERROR_REFRESH_TEXTS = ("Refresh page", "Refresh the page", "Refresh",
                        "Try again", "Reload")


def click_refresh(page: Page) -> bool:
    """Click the card's own Refresh button. True if a click landed.

    Safe to click here in a way it would not be on a normal page: we only get
    here once the page has been identified as the error card — a short body,
    error wording, no listing controls on it — so there is nothing else for the
    click to hit."""
    for text in _ERROR_REFRESH_TEXTS:
        for role in ("button", "link"):
            try:
                page.get_by_role(role, name=text, exact=False).first.click(
                    timeout=2500)
                return True
            except Exception:
                continue
    return False


def recover_from_error_page(page: Page, attempts: int = 2) -> bool:
    """Vinted sometimes serves an error card — "Something went wrong", with a
    Refresh button — instead of the page asked for. It is transient: the thing
    it asks for (reload) almost always works.

    Left alone it was read as a real page, so a publish carried on against a
    page with no form on it and failed in a way that said nothing useful.

    Reloads rather than clicking the Refresh button: a reload does exactly what
    the button does, with none of the risk of a click landing on the wrong
    control on a page we have already established is not the one we expected.
    Returns True if the page is usable (either it was fine, or a reload fixed
    it)."""
    for _attempt in range(attempts):
        if not on_error_page(page):
            if _attempt:            # only if we actually cleared one
                save_screenshot(page, "error_card_cleared")
            return True
        # Leave a trace. This used to happen silently, so "did it recover?"
        # was unanswerable after the fact — and the screenshots are what
        # identified the card as a dialog in the first place.
        save_screenshot(page, f"error_card_seen_{_attempt + 1}")
        try:
            # Press the button the card offers, exactly as a person would.
            # Reload only as the fallback: it does the same job, but the click
            # is what the page asks for and what the user watched not happen.
            if not click_refresh(page):
                page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(2500)   # let the app boot before judging it
        except Exception:
            # Same posture as the probe: a recovery we cannot perform means we
            # cannot fix it, never that the caller should fall over.
            return False
    cleared = not on_error_page(page)
    save_screenshot(page, "error_card_cleared" if cleared else "error_card_stuck")
    return cleared


def goto(page: Page, url: str, **kwargs):
    """Navigate, then clear Vinted's error card before anything reads the page.

    Every navigation goes through here because the card can be served for ANY
    page, not just the first. The recovery used to run only at the login check,
    so a card that appeared once the browser was already working was simply
    acted upon — the user's report was "the error popped up and nothing
    happened", and that is exactly what nothing-happening looked like."""
    kwargs.setdefault("wait_until", "domcontentloaded")
    response = page.goto(url, **kwargs)
    recover_from_error_page(page)
    return response


def wait_for_app_ready(page: Page, timeout_s: float = 90) -> None:
    """Vinted often bounces through /session-refresh — a bare spinner page that
    rotates its auth token — before landing on the real page. It can be SLOW
    (user-observed: tens of seconds). Judging login state during the spinner
    produces a false 'logged out', so wait for the redirect to finish and the
    header to render first.

    An error card is reloaded away first: judging login (or anything else) on
    Vinted's "Something went wrong" page reads as logged out and throws away a
    session that is perfectly fine."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if "session-refresh" not in page.url:
                break
            page.wait_for_timeout(500)
        except PlaywrightError:
            return
    recover_from_error_page(page)
    try:
        page.wait_for_selector("header", timeout=15_000)
    except PlaywrightError:
        pass  # page may legitimately have no <header>; heuristics handle it


def is_logged_in(page: Page) -> bool:
    wait_for_app_ready(page)
    try:
        verdict = page.evaluate(S.IS_LOGGED_IN_JS)
    except PlaywrightError:
        verdict = "unknown"
    if verdict == "in":
        return True
    if verdict == "out":
        return False
    # Ambiguous — fall back to marker probing; still ambiguous means we pause
    # rather than act on a session we can't confirm.
    if _any_visible(page, S.LOGGED_IN_MARKERS):
        return True
    return False


def require_logged_in(page: Page) -> None:
    assert_not_blocked(page)
    if not is_logged_in(page):
        try:
            stuck_refreshing = "session-refresh" in page.url
        except PlaywrightError:
            stuck_refreshing = False
        shot = save_screenshot(page, "logged_out")
        if stuck_refreshing:
            raise VintedNotLoggedIn(
                f"Vinted's session-refresh page never finished loading — the "
                f"stored session may be stale. Open the login browser from "
                f"/vinted, and if it also hangs on a spinner, log out/in there "
                f"(worst case: delete data/browser_profile and log in fresh). "
                f"Screenshot: {shot}"
            )
        raise VintedNotLoggedIn(
            f"Not logged in to Vinted (or the logged-in marker changed). "
            f"Run the login flow from the /vinted page. Screenshot: {shot}"
        )


def wait_for_manual_close(context: BrowserContext, timeout_s: int = 1200) -> None:
    """Block until the user closes the browser window (or timeout)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if not context.pages:
                return
            context.pages[0].wait_for_timeout(1000)
        except PlaywrightError:
            return  # context closed
