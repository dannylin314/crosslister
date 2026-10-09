"""Vinted is not touched while a VPN is carrying the traffic.

These accounts have only ever been driven from the home connection. A VPN
switched on for something else entirely — Polymarket, say — must not quietly
take Vinted with it: appearing from a shared VPN exit is the pattern that reads
as evasion, and one of the three logins is already blocked.

The inverse of require_nordvpn, and fail-closed in the same way: only a
confirmed ordinary egress opens the browser.
"""
import subprocess

import pytest

from app.platforms.vinted.session import (VintedNoVpn, assert_no_vpn,
                                          looks_like_vpn)


# ---- recognising a tunnel ----

def test_the_real_adapters_are_recognised():
    """NordLynx is what this machine actually egresses through with the VPN on."""
    assert looks_like_vpn("NordLynx")
    assert looks_like_vpn("TAP-NordVPN Windows Adapter V9")


def test_other_vendors_count_too():
    for name in ("Mullvad tunnel", "ProtonVPN TUN", "Surfshark", "WireGuard Tunnel",
                 "OpenVPN Wintun", "Tailscale"):
        assert looks_like_vpn(name), name


def test_an_ordinary_connection_is_not_a_tunnel():
    assert not looks_like_vpn("Ethernet", "Realtek Gaming 2.5GbE Family Controller")
    assert not looks_like_vpn("Wi-Fi", "Intel(R) Wi-Fi 6E AX211 160MHz")


def test_the_description_is_read_as_well_as_the_name():
    """Adapters are often renamed; the description gives it away."""
    assert looks_like_vpn("Local Area Connection 4", "TAP-Windows Adapter V9")


# ---- the guard ----

def run_with(monkeypatch, stdout, *, on=True, nord_required=False, raises=None):
    monkeypatch.setattr("app.config.vinted_refuse_on_vpn", lambda: on)
    monkeypatch.setattr("app.config.vinted_require_nordvpn", lambda: nord_required)

    def fake_run(*_a, **_k):
        if raises:
            raise raises
        return subprocess.CompletedProcess([], 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return assert_no_vpn


def test_a_vpn_egress_is_refused(monkeypatch):
    guard = run_with(monkeypatch, "EGRESS=NordLynx|NordLynx Tunnel")
    with pytest.raises(VintedNoVpn) as caught:
        guard()
    assert "NordLynx" in str(caught.value)


def test_an_ordinary_egress_is_allowed(monkeypatch):
    guard = run_with(monkeypatch, "EGRESS=Ethernet|Realtek Gaming 2.5GbE")
    guard()          # must not raise


def test_the_guard_off_allows_anything(monkeypatch):
    guard = run_with(monkeypatch, "EGRESS=NordLynx|NordLynx Tunnel", on=False)
    guard()


def test_an_unreadable_probe_refuses(monkeypatch):
    """Fail-closed: not knowing is not permission."""
    guard = run_with(monkeypatch, "EGRESS=ERR|Find-NetRoute blew up")
    with pytest.raises(VintedNoVpn):
        guard()


def test_empty_output_refuses(monkeypatch):
    guard = run_with(monkeypatch, "")
    with pytest.raises(VintedNoVpn):
        guard()


def test_a_timeout_refuses(monkeypatch):
    guard = run_with(monkeypatch, "",
                     raises=subprocess.TimeoutExpired(cmd="powershell", timeout=15))
    with pytest.raises(VintedNoVpn):
        guard()


def test_no_powershell_refuses(monkeypatch):
    guard = run_with(monkeypatch, "", raises=FileNotFoundError())
    with pytest.raises(VintedNoVpn):
        guard()


def test_the_two_guards_together_are_a_contradiction(monkeypatch):
    """One demands the VPN, the other forbids it. Say so rather than picking."""
    guard = run_with(monkeypatch, "EGRESS=Ethernet|Realtek", nord_required=True)
    with pytest.raises(VintedNoVpn) as caught:
        guard()
    assert "both" in str(caught.value).lower()


def test_the_browser_opener_calls_it(monkeypatch):
    """The guard is worthless if nothing runs it."""
    import inspect

    from app.platforms.vinted import session
    source = inspect.getsource(session)
    # once where it is defined, at least once where the browser is opened
    assert source.count("assert_no_vpn()") >= 2, "defined but never called"
    before_lock = source.split("_BROWSER_LOCK.acquire", 1)[0]
    assert "assert_no_vpn()" in before_lock,         "the check must run BEFORE the browser lock is taken"
