"""稳定请求 owner / 唯一租约，不依赖 DB 或实际上游。"""

import gc
import weakref

import pytest

from src.engine.half_open import HalfOpenGuard
from src.engine.inflight import InflightGuard, InflightLease, InflightTracker, RequestLifetime


@pytest.mark.parametrize("elapsed", [600, 1200, 3600])
def test_active_request_survives_ttl_and_out_of_order_release(elapsed):
    clock = [0.0]
    tracker = InflightTracker(now=lambda: clock[0])
    guard = InflightGuard(lambda: 2, tracker=tracker)
    first, second = RequestLifetime(), RequestLifetime()
    a = guard.acquire("c", owner=first)
    b = guard.acquire("c", owner=second)
    clock[0] = elapsed
    assert guard.blocked("c")
    assert guard.total() == 2
    guard.release(b)
    guard.release(b)
    guard.release("c")  # key-only legacy release cannot take a's slot
    assert guard.count("c") == 1
    a.release()
    assert guard.total() == 0
    assert a.released and b.released
    unlimited = InflightGuard(lambda: 0)
    assert not unlimited.blocked("c")


def test_inflight_owner_close_gc_legacy_and_late_release():
    clock = [0.0]
    tracker = InflightTracker(now=lambda: clock[0])
    owner = RequestLifetime()
    old = tracker.acquire("c", owner=owner)
    owner.close()
    owner.close()
    replacement_owner = RequestLifetime()
    replacement = tracker.acquire("c", owner=replacement_owner)
    assert old.released
    old.release()
    legacy = tracker.acquire("c")
    tracker.release("c")
    assert legacy.released and tracker.count("c") == 1
    foreign = InflightTracker()
    foreign.release(replacement)
    forged = InflightLease("c", 0, None, tracker)
    tracker.release(forged)
    assert tracker.count("c") == 1
    ref = weakref.ref(replacement_owner)
    del replacement_owner
    gc.collect()
    assert ref() is None  # neither token nor manager keeps the owner alive
    assert tracker.total() == 0
    replacement.release()
    legacy = tracker.acquire("c")
    clock[0] = 601
    assert tracker.count("c") == 0
    assert legacy.released
    tracker.release("c")


@pytest.mark.parametrize("elapsed", [600, 1200, 3600])
def test_half_open_active_owner_keeps_probe_and_exact_confirmation(elapsed):
    clock = [0.0]
    guard = HalfOpenGuard(now=lambda: clock[0])
    key = ("c", "model")
    owner, other = RequestLifetime(), RequestLifetime()
    token = guard.try_acquire(key, owner=owner)
    assert token is not None
    clock[0] = elapsed
    assert guard.acquired(key)
    assert guard.try_acquire(key, owner=other) is None
    assert not guard.acquire(key)
    guard.release(key)
    guard.confirm(key)
    assert guard.acquired(key) and not guard.recovered(key)
    HalfOpenGuard().confirm(token)  # different manager cannot confirm it
    token.confirm()
    assert token.released and guard.recovered(key)
    token.confirm()
    token.release()
    clock[0] += 121
    assert not guard.recovered(key)


def test_half_open_closed_gc_and_old_confirm_do_not_touch_new_probe():
    clock = [0.0]
    guard = HalfOpenGuard(now=lambda: clock[0])
    key = ("c", "")
    first, second = RequestLifetime(), RequestLifetime()
    old = guard.try_acquire(key, owner=first)
    first.close()
    new = guard.try_acquire(key, owner=second)
    assert old is not None and new is not None and old.released
    old.confirm()
    old.release()
    assert guard.acquired(key) and not guard.recovered(key)
    ref = weakref.ref(second)
    del second
    gc.collect()
    assert ref() is None
    new.confirm()  # GC'd owner cannot confirm successful recovery
    assert not guard.acquired(key) and not guard.recovered(key)
    owner = RequestLifetime()
    token = guard.try_acquire(key, owner=owner)
    assert token is not None
    token.release()
    token.release()
    assert token.released and not guard.acquired(key)
    # Legacy ownerless lease retains TTL and key-only compatibility.
    assert guard.acquire(key)
    clock[0] = 601
    assert not guard.acquired(key)
    assert guard.acquire(key)
    guard.confirm(key)
    assert guard.recovered(key)
    guard.reset(*key)
    assert not guard.recovered(key)
    guard.confirm(key)  # historical API may confirm without a pending lease
    assert guard.recovered(key)
    guard.release(key)
