"""Pacer 非阻塞原子准入与 legacy 共用真实配额。"""

import asyncio

import pytest

from src.tasks.pacer import Pacer


def test_readiness_is_pure_stable_and_does_not_reserve_future_slot():
    clock = [0.0]
    pacer = Pacer(5, 5, allow_concurrent=True, max_concurrency=2, now=lambda: clock[0])
    token = pacer.try_acquire("a")
    assert token is not None
    token.release()
    token.release()
    ready = pacer.minimum_wait("a")
    assert ready is not None and 5 <= ready <= 6.25
    state = pacer._random.getstate()
    counters = (dict(pacer._inflight), dict(pacer._bucket_started), dict(pacer._starts))
    for _ in range(20):
        assert pacer.minimum_wait("a") == ready
        assert pacer.try_acquire("a") is None
    assert pacer._random.getstate() == state
    assert counters == (pacer._inflight, pacer._bucket_started, pacer._starts)
    clock[0] = ready
    next_token = pacer.try_acquire("a")
    assert next_token is not None
    assert pacer.running("a") == 1
    next_token.release()


def test_hard_limit_shared_legacy_release_cannot_release_owned():
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=2)
    a = pacer.try_acquire("a")
    b = pacer.try_acquire("a")
    other = pacer.try_acquire("b")
    assert a is not None and b is not None and other is not None
    assert pacer.running("a") == 2 and pacer.running("b") == 1
    assert pacer.minimum_wait("a") is None
    assert pacer.try_acquire("a") is None
    pacer.release("a")
    assert pacer.running("a") == 2
    b.release()
    b.release()
    assert pacer.running("a") == 1
    assert pacer.try_acquire("a") is not None
    a.release()
    other.release()


@pytest.mark.asyncio
async def test_legacy_and_owned_admission_use_same_counter_and_window():
    clock = [0.0]
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=2,
                  max_requests_per_window=2, window_seconds=60, now=lambda: clock[0])
    await pacer.wait_turn("a")
    owned = pacer.try_acquire("a")
    assert owned is not None and pacer.running("a") == 2
    assert pacer.try_acquire("a") is None
    pacer.release("a")
    pacer.release("a")
    assert pacer.running("a") == 1
    owned.release()
    assert pacer.running("a") == 0
    assert pacer.minimum_wait("a") == 60
    assert pacer.try_acquire("a") is None
    clock[0] = 60
    assert pacer.try_acquire("a") is not None
    assert pacer._starts["a"] == [60]


def test_long_stream_still_capped_after_window_expires_and_live_limit_updates():
    clock = [0.0]
    limit, window, requests = [1], [60], [1]
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=lambda: limit[0],
                  window_seconds=lambda: window[0], max_requests_per_window=lambda: requests[0],
                  now=lambda: clock[0])
    token = pacer.try_acquire("a")
    assert token is not None
    clock[0] = 1200
    assert pacer.minimum_wait("a") is None
    assert pacer.try_acquire("a") is None
    limit[0] = 2
    second = pacer.try_acquire("a")
    assert second is not None
    second.release()
    token.release()
    assert pacer.minimum_wait("a") == 60
    requests[0] = 2
    assert pacer.minimum_wait("a") == 0
    extra = pacer.try_acquire("a")
    assert extra is not None
    extra.release()
    window[0] = 0
    assert pacer.try_acquire("a") is not None


@pytest.mark.asyncio
async def test_wait_change_release_and_timeout_and_cancel_do_not_leak():
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=1)
    token = pacer.try_acquire()
    assert token is not None
    waiter = asyncio.create_task(pacer.wait_change(1))
    await asyncio.sleep(0)
    token.release()
    assert await waiter
    assert not await pacer.wait_change(0)
    held = pacer.try_acquire()
    assert held is not None
    waiter = asyncio.create_task(pacer.wait_change(1))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert pacer.running() == 1
    held.release()
    assert pacer.running() == 0


@pytest.mark.asyncio
async def test_strict_mode_sync_admission_interval_hot_update_and_legacy_lock():
    clock, low, high = [0.0], [5.0], [5.0]
    pacer = Pacer(lambda: low[0], lambda: high[0], now=lambda: clock[0])
    assert pacer.minimum_wait() == 0
    token = pacer.try_acquire("ignored")
    assert token is not None and pacer.running() == 1
    token.release()
    assert pacer.running("ignored") == 0
    remaining = pacer.minimum_wait()
    assert remaining is not None and remaining >= 5
    assert pacer.try_acquire() is None
    low[0], high[0] = 10, 10
    assert pacer.minimum_wait() == 10
    assert pacer.try_acquire() is None
    stable = pacer.minimum_wait()
    assert stable is not None and 10 <= stable <= 12.5
    assert pacer.minimum_wait() == stable
    clock[0] = 20
    token = pacer.try_acquire()
    assert token is not None
    token.release()
    async with pacer._lock:
        assert pacer.try_acquire() is None
    pacer.release()  # strict legacy release still no-op


def test_concurrent_hot_bounds_and_idle_sweep_clear_stable_readiness():
    clock, bounds = [0.0], [5.0]
    pacer = Pacer(lambda: bounds[0], lambda: bounds[0], allow_concurrent=True,
                  now=lambda: clock[0])
    token = pacer.try_acquire("a")
    assert token is not None
    token.release()
    bounds[0] = 10
    assert pacer.minimum_wait("a") == 10
    assert pacer.try_acquire("a") is None
    state = pacer._random.getstate()
    assert pacer.try_acquire("a") is None
    assert pacer._random.getstate() == state
    clock[0] = 120
    token = pacer.try_acquire("b")
    assert token is not None
    token.release()
    assert "a" not in pacer._ready_at and "a" not in pacer._ready_bounds


def test_disabled_concurrent_counts_owned_and_foreign_manager_cannot_release():
    pacer = Pacer(0, 0, allow_concurrent=True)
    token = pacer.try_acquire()
    assert token is not None and pacer.running() == 1
    Pacer(0, 0)._release_lease(token)
    assert pacer.running() == 1
    token.release()
    assert pacer.running() == 0
    pacer._release_bucket("missing")


@pytest.mark.asyncio
async def test_legacy_future_reservation_is_not_an_active_stream_and_cancel_rolls_back():
    clock = [0.0]
    sleeping = asyncio.Event()

    async def sleep(_seconds):
        sleeping.set()
        await asyncio.Future()

    pacer = Pacer(5, 5, allow_concurrent=True, max_concurrency=2,
                  window_seconds=60, max_requests_per_window=2,
                  now=lambda: clock[0], sleep=sleep)
    await pacer.wait_turn("a")
    pacer.release("a")
    pending = asyncio.create_task(pacer.wait_turn("a"))
    await sleeping.wait()
    assert pacer.running("a") == 1
    assert pacer.minimum_wait("a") > 0
    assert pacer.try_acquire("a") is None
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert pacer.running("a") == 0
    assert pacer._starts["a"] == [0]


@pytest.mark.asyncio
async def test_strict_legacy_start_refreshes_owned_ready_time():
    clock = [0.0]
    pacer = Pacer(5, 5, now=lambda: clock[0])
    owned = pacer.try_acquire()
    assert owned is not None
    owned.release()
    clock[0] = 20
    await pacer.wait_turn()
    assert pacer.minimum_wait() >= 5
    assert pacer.try_acquire() is None


@pytest.mark.asyncio
async def test_cancel_after_immediate_admission_releases_exact_token():
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=2)
    admitted = asyncio.Event()
    other = pacer.try_acquire("a")
    assert other is not None

    async def request():
        token = pacer.try_acquire("a")
        assert token is not None
        try:
            admitted.set()
            await asyncio.Future()
        finally:
            token.release()

    task = asyncio.create_task(request())
    await admitted.wait()
    assert pacer.running("a") == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pacer.running("a") == 1
    other.release()
    assert pacer.running("a") == 0
