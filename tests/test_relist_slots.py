"""A relist deletes the live listing before it reposts, so it must never start
without enough hourly budget to finish — and if the repost fails anyway, the
draft has to be re-queued rather than lost.

This is the bug that deleted 7 listings and left nothing to publish: the queue
started relists with one slot left, the delete used it, and the draft step died
on the rate limiter.
"""
import time

import pytest

from app import jobs
from app.platforms.vinted.util import RateLimited, RateLimiter


@pytest.fixture()
def store(tmp_path):
    return tmp_path / "vinted_actions.json"


def fill(store, used, cap=20):
    limiter = RateLimiter(cap, store_path=store)
    for _ in range(used):
        limiter.check_and_record("test")
    return limiter


# ---------- the limiter can count slots ----------

def test_free_slots_counts_what_is_left(store):
    assert fill(store, 0).free_slots() == 20
    assert fill(store, 18).free_slots() == 2


def test_two_slots_needed_but_only_one_left(store):
    limiter = fill(store, 19)
    assert limiter.seconds_until_slots(1) == 0.0     # one action could run…
    assert limiter.seconds_until_slots(2) > 0.0      # …but a relist could not


def test_waiting_time_is_when_the_nth_oldest_action_ages_out(store):
    """Slots free up one at a time, oldest first — so waiting for two takes
    longer than waiting for one."""
    import json
    now = time.time()
    # 20 actions, the oldest an hour-minus-10-minutes ago, then 1/min after it
    store.write_text(json.dumps([now - 3000 + i * 60 for i in range(20)]))
    limiter = RateLimiter(20, store_path=store)

    wait_one = limiter.seconds_until_slots(1)
    wait_two = limiter.seconds_until_slots(2)
    assert 590 < wait_one < 610          # ~10 min until the oldest ages out
    assert 650 < wait_two < 670          # ~11 min for the second
    assert wait_two - wait_one == pytest.approx(60, abs=2)


def test_a_cap_smaller_than_the_task_never_pretends_to_be_ready(store):
    limiter = RateLimiter(1, store_path=store)
    limiter.check_and_record("test")
    assert limiter.seconds_until_slots(2) == float("inf")


# ---------- the queue holds multi-step jobs until they can finish ----------

def _limiter_wait(monkeypatch, store, used, cap=20):
    fill(store, used, cap)
    monkeypatch.setattr(jobs, "load_yaml_live",
                        lambda: {"vinted": {"max_actions_per_hour": cap}})
    monkeypatch.setattr("app.paths.data_dir", lambda: store.parent)


def test_relist_needs_two_slots_a_draft_needs_one(monkeypatch, store):
    _limiter_wait(monkeypatch, store, used=19)
    assert jobs._vinted_slot_wait("vinted-draft") == 0.0     # one action fits
    assert jobs._vinted_slot_wait("vinted-relist") > 0.0     # two do not
    assert jobs.ACTION_SLOTS["vinted-relist"] == 2


def test_plenty_of_budget_lets_a_relist_start(monkeypatch, store):
    _limiter_wait(monkeypatch, store, used=5)
    assert jobs._vinted_slot_wait("vinted-relist") == 0.0


# ---------- the relist refuses to start rather than delete-and-strand ----------

def test_relist_aborts_before_deleting_when_budget_is_short(monkeypatch, store,
                                                            session, data_dir):
    from app.models import Item, Listing, ListingStatus, Photo, Platform, generate_sku
    from app.routes import vinted as vr

    item = Item(sku=generate_sku(session), title="Nearly relisted",
                status=ItemStatus_LISTED())
    session.add(item)
    session.flush()
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="4242", status=ListingStatus.ACTIVE))
    session.commit()

    monkeypatch.setattr(vr, "_vinted_slot_wait", lambda action="": 300.0, raising=False)
    monkeypatch.setattr(jobs, "_vinted_slot_wait", lambda action="": 300.0)

    def explode(account=None):
        raise AssertionError("must not open a browser without budget to finish")

    monkeypatch.setattr(vr, "_adapter", explode)

    with pytest.raises(RateLimited) as caught:
        vr._vinted_relist_refresh_core(item.id)
    assert "Nothing was deleted" in str(caught.value)

    session.expire_all()
    listing = session.query(Listing).one()
    assert listing.status == ListingStatus.ACTIVE      # untouched


def ItemStatus_LISTED():
    from app.models import ItemStatus
    return ItemStatus.LISTED


# ---------- a failed draft after a successful delete is re-queued ----------

def test_a_failed_draft_after_the_delete_is_requeued(monkeypatch, session, data_dir):
    from app.models import Item, ItemStatus, Job, Listing, ListingStatus, Photo, \
        Platform, generate_sku
    from app.routes import vinted as vr

    item = Item(sku=generate_sku(session), title="Deleted then stranded",
                status=ItemStatus.LISTED)
    session.add(item)
    session.flush()
    session.add(Photo(item_id=item.id, filename="a.jpg", original_filename="a.jpg"))
    session.add(Listing(item_id=item.id, platform=Platform.VINTED,
                        platform_listing_id="5150", status=ListingStatus.ACTIVE))
    session.commit()
    item_id = item.id

    monkeypatch.setattr(jobs, "_vinted_slot_wait", lambda action="": 0.0)
    monkeypatch.setattr(vr, "_prepare_photos_for_relist", lambda iid: 1)
    monkeypatch.setattr(vr, "_vinted_draft_core",
                        lambda iid, account=None, with_price=False:
                        "CL-X: draft failed — Vinted rate limit reached")

    class DeletesFine:
        def delist(self, ref):
            pass

    monkeypatch.setattr(vr, "_adapter", lambda account=None: DeletesFine())
    result = vr._vinted_relist_refresh_core(item_id)

    assert "re-queued" in result
    session.expire_all()
    queued = session.query(Job).filter(Job.action == "vinted-draft",
                                       Job.status == "queued").all()
    assert len(queued) == 1, "the draft must not be silently lost"
    assert queued[0].item_id == item_id
