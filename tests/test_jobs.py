from app import jobs


def _cfg(monkeypatch, **queue):
    # pacing is read live (uncached) so edits apply without a restart
    monkeypatch.setattr(jobs, "load_yaml_live", lambda: {"queue": queue})


def test_gap_ebay_is_a_short_courtesy_delay(monkeypatch):
    _cfg(monkeypatch, min_interval_minutes=2, max_interval_minutes=6,
         ebay_interval_seconds=1)
    # eBay is an API — near-instant, no minutes-long spacing
    assert jobs._gap_seconds("ebay-list") == 1.0


def test_gap_ebay_respects_configured_seconds(monkeypatch):
    _cfg(monkeypatch, ebay_interval_seconds=0)
    assert jobs._gap_seconds("ebay-list") == 0.0


def test_gap_vinted_uses_the_configured_seconds(monkeypatch):
    _cfg(monkeypatch, min_interval_seconds=30, max_interval_seconds=30)
    for _ in range(50):
        assert jobs._gap_seconds("vinted-list") == 30.0


def test_gap_vinted_jitters_between_bounds(monkeypatch):
    _cfg(monkeypatch, min_interval_seconds=30, max_interval_seconds=90)
    gaps = {jobs._gap_seconds("vinted-list") for _ in range(50)}
    assert all(30.0 <= g <= 90.0 for g in gaps)
    assert len(gaps) > 1  # actually jittered, not pinned to a bound


def test_gap_vinted_falls_back_to_the_old_minutes_keys(monkeypatch):
    """An untouched config.yaml keeps the spacing it always had."""
    _cfg(monkeypatch, min_interval_minutes=2, max_interval_minutes=6)
    for _ in range(50):
        gap = jobs._gap_seconds("vinted-list")
        assert 120.0 <= gap <= 360.0


def test_gap_vinted_defaults_to_30s(monkeypatch):
    _cfg(monkeypatch)
    assert jobs._gap_seconds("vinted-list") == 30.0


def test_seconds_win_over_the_legacy_minutes_keys(monkeypatch):
    _cfg(monkeypatch, min_interval_seconds=30, max_interval_seconds=30,
         min_interval_minutes=2, max_interval_minutes=6)
    assert jobs._gap_seconds("vinted-list") == 30.0


def test_pacing_is_read_live_so_edits_apply_without_a_restart(monkeypatch, tmp_path):
    """The app runs for days; a cached config read at startup would make a
    tuning edit look like it did nothing."""
    from app import config

    written = {"queue": {"min_interval_seconds": 5, "max_interval_seconds": 5},
               "vinted": {"max_actions_per_hour": 20}}
    calls = []

    def fake_live():
        calls.append(1)
        return written

    monkeypatch.setattr(jobs, "load_yaml_live", fake_live)
    assert jobs._gap_seconds("vinted-list") == 5.0

    written["queue"]["min_interval_seconds"] = 45      # edited on disk
    written["queue"]["max_interval_seconds"] = 45
    assert jobs._gap_seconds("vinted-list") == 45.0    # picked up, no restart
    assert len(calls) == 2                             # re-read each time

    # and the real loader actually bypasses the cache
    assert config.load_yaml_live() is not config.load_yaml_live()


def test_hourly_cap_comes_from_config(monkeypatch, data_dir):
    monkeypatch.setattr(jobs, "load_yaml_live",
                        lambda: {"vinted": {"max_actions_per_hour": 20}})
    from app.platforms.vinted.util import RateLimiter

    limiter = RateLimiter(20)
    for _ in range(20):
        limiter.check_and_record("test")
    assert jobs._vinted_slot_wait() > 0        # 20 used this hour -> queue holds
