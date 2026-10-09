"""Turning the hourly Vinted cap off.

`max_actions_per_hour: 0` means no cap. The queue gap is then the only thing
pacing Vinted work, which is the point: one visible browser task at a time,
30 seconds apart, but no hour-long wall after N of them.
"""
import time

import pytest

from app.platforms.vinted.util import RateLimited, RateLimiter


@pytest.fixture
def store(tmp_path):
    return tmp_path / "actions.json"


def test_zero_means_no_cap(store):
    limiter = RateLimiter(0, store)
    for _ in range(200):
        limiter.check_and_record("publish")      # never raises


def test_nothing_ever_waits_when_it_is_off(store):
    limiter = RateLimiter(0, store)
    for _ in range(50):
        limiter.check_and_record()
    assert limiter.seconds_until_slot() == 0.0
    assert limiter.seconds_until_slots(10) == 0.0


def test_a_multi_step_task_is_never_refused_when_it_is_off(store):
    """A relist reserves two slots before it starts; with no cap it always
    gets them, so it can't be the thing that strands a deleted listing."""
    limiter = RateLimiter(0, store)
    assert limiter.seconds_until_slots(2) == 0.0
    assert limiter.free_slots() > 1000


def test_actions_are_still_recorded_so_the_cap_can_come_back(store):
    """Switching the cap off shouldn't blank the history — turning it back on
    has to see the real recent activity, not a clean slate."""
    off = RateLimiter(0, store)
    for _ in range(5):
        off.check_and_record()
    assert RateLimiter(20, store).free_slots() == 15


def test_a_negative_cap_is_treated_as_off(store):
    RateLimiter(-1, store).check_and_record()


def test_a_real_cap_still_binds(store):
    limiter = RateLimiter(2, store)
    limiter.check_and_record()
    limiter.check_and_record()
    with pytest.raises(RateLimited):
        limiter.check_and_record()
    assert limiter.seconds_until_slot() > 0


def test_an_expired_stamp_frees_a_slot_under_a_real_cap(store):
    store.write_text(f"[{time.time() - 4000}]", encoding="utf-8")
    assert RateLimiter(1, store).free_slots() == 1
