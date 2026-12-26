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


@pytest.mark.parametrize("strict", [False, True])
def test_start_interval_opt_in_and_each_active_start_refreshes_ready(strict):
    clock = [0.0]
    pacer = Pacer(3, 3, allow_concurrent=True, strict_start_interval=strict,
                  max_concurrency=3, now=lambda: clock[0])
    pacer.next_interval = lambda: 3
    assert pacer.strict_start_interval is strict
    first = pacer.try_acquire("uid")
    assert first is not None
    assert pacer.minimum_wait("uid") == (3 if strict else 0)
    state = (dict(pacer._inflight), dict(pacer._bucket_started), pacer._random.getstate())
    for _ in range(3):
        assert pacer.minimum_wait("uid") == (3 if strict else 0)
    assert state == (pacer._inflight, pacer._bucket_started, pacer._random.getstate())
    if strict:
        assert pacer.try_acquire("uid") is None
    clock[0] = 3
    second = pacer.try_acquire("uid")
    assert second is not None
    assert pacer.minimum_wait("uid") == (3 if strict else 0)
    assert pacer._bucket_started["uid"] == (3 if strict else 0)
    first.release()
    assert pacer.running("uid") == 1
    second.release()
    assert pacer.minimum_wait("uid") == (3 if strict else 0)


async def test_strict_legacy_cancel_has_no_future_slot_or_window_credit():
    clock = [0.0]
    sleeping = asyncio.Event()

    async def sleep(seconds):
        assert 0 < seconds <= 0.25
        sleeping.set()
        await asyncio.Future()

    pacer = Pacer(3, 3, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=3, window_seconds=60, max_requests_per_window=6,
                  now=lambda: clock[0], sleep=sleep)
    pacer.next_interval = lambda: 3
    first = pacer.try_acquire("uid")
    assert first is not None
    pending = [asyncio.create_task(pacer.wait_turn("uid")) for _ in range(2)]
    await sleeping.wait()
    await asyncio.sleep(0)
    assert pacer.running("uid") == 1
    assert pacer._bucket_started["uid"] == 0
    assert pacer._starts["uid"] == [0]
    assert pacer._waiters == {"uid": 2}
    other = pacer.try_acquire("other-uid")
    assert other is not None
    for index, task in enumerate(pending):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pacer._waiters == ({"uid": 1} if index == 0 else {})
    first.release()
    first.release()
    other.release()
    assert pacer._inflight == pacer._owned_counts == {} and pacer._leases == set()
    assert pacer._starts["uid"] == [0]
    clock[0] = 3
    await pacer.wait_turn("uid")
    assert pacer.running("uid") == 1 and pacer._starts["uid"] == [0, 3]
    pacer.release("uid")
    assert pacer.running("uid") == 0


async def test_strict_legacy_and_owned_share_six_actual_starts_per_window():
    clock = [0.0]
    pacer = Pacer(3, 3, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=1, window_seconds=60, max_requests_per_window=6,
                  now=lambda: clock[0])
    pacer.next_interval = lambda: 3
    for index in range(6):
        clock[0] = index * 3
        if index % 2:
            await pacer.wait_turn("uid")
            pacer.release("uid")
        else:
            lease = pacer.try_acquire("uid")
            assert lease is not None
            pacer.release("uid")  # key-only release cannot return this lease
            assert pacer.running("uid") == 1
            lease.release()
        assert pacer.running("uid") == 0
    assert pacer._starts["uid"] == [0, 3, 6, 9, 12, 15]
    clock[0] = 18
    assert pacer.minimum_wait("uid") == 42
    assert pacer.try_acquire("uid") is None
    assert pacer.try_acquire("another-uid") is not None
    clock[0] = 60
    lease = pacer.try_acquire("uid")
    assert lease is not None
    assert pacer._starts["uid"] == [3, 6, 9, 12, 15, 60]
    lease.release()


async def test_strict_waiter_rechecks_hot_bounds_and_window_without_reserving():
    clock, bounds, window, requests = [0.0], [3.0], [60.0], [1]
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        assert pacer.running("uid") == 0 and pacer._starts["uid"] == [0]
        bounds[0], window[0], requests[0] = 0, 0, 0
        clock[0] += seconds

    pacer = Pacer(lambda: bounds[0], lambda: bounds[0], allow_concurrent=True,
                  strict_start_interval=True, max_concurrency=2,
                  window_seconds=lambda: window[0], max_requests_per_window=lambda: requests[0],
                  now=lambda: clock[0], sleep=sleep)
    lease = pacer.try_acquire("uid")
    assert lease is not None
    lease.release()
    await pacer.wait_turn("uid")
    assert slept == [0.25]
    assert pacer._bucket_started["uid"] == 0.25 and pacer.running("uid") == 1
    pacer.release("uid")
    assert pacer._waiters == {}
    window[0], requests[0] = 60, 1
    assert pacer.minimum_wait("uid") == 59.75


async def test_strict_waiter_observes_release_hot_cap_and_long_stream():
    clock, limit = [0.0], [1]
    pacer = Pacer(0, 0, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=lambda: limit[0], window_seconds=60,
                  max_requests_per_window=6, now=lambda: clock[0])
    first = pacer.try_acquire("uid")
    assert first is not None
    clock[0] = 120
    assert pacer.minimum_wait("uid") is None
    calls = []

    async def wait_change():
        calls.append(True)
        assert pacer.running("uid") == 1
        limit[0] = 2
        return False

    pacer.wait_change = wait_change
    await pacer.wait_turn("uid")
    assert calls == [True] and pacer.running("uid") == 2
    assert pacer._starts["uid"] == [120]
    pacer.release("uid")
    assert pacer.running("uid") == 1
    first.release()
    assert pacer.running("uid") == 0
    assert pacer._waiters == {}


async def test_strict_waiter_cancel_at_full_cap_and_invalid_hot_bounds_cleanup():
    bounds = [0.0]
    pacer = Pacer(lambda: bounds[0], lambda: bounds[0], allow_concurrent=True,
                  strict_start_interval=True, max_concurrency=1)
    first = pacer.try_acquire("uid")
    assert first is not None
    pending = asyncio.create_task(pacer.wait_turn("uid"))
    await asyncio.sleep(0)
    assert pacer._waiters == {"uid": 1} and pacer.running("uid") == 1
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert pacer._waiters == {} and pacer.running("uid") == 1
    bounds[0] = -1
    with pytest.raises(ValueError, match="non-negative"):
        await pacer.wait_turn("uid")
    assert pacer._waiters == {} and pacer.running("uid") == 1
    first.release()
    assert pacer.running("uid") == 0


async def test_strict_zero_interval_legacy_counts_and_lock_wait_does_not_leak():
    pacer = Pacer(0, 0, allow_concurrent=True, strict_start_interval=True)
    await pacer._lock.acquire()

    async def wait_change():
        assert pacer.minimum_wait() == 0 and pacer.running() == 0
        pacer._lock.release()
        return True

    pacer.wait_change = wait_change
    await pacer.wait_turn()
    assert pacer.running() == 1 and pacer._leases == set()
    assert pacer._waiters == {}
    owned = pacer.try_acquire()
    assert owned is not None and pacer.running() == 2
    pacer.release()
    pacer.release()
    assert pacer.running() == 1
    owned.release()
    assert pacer.running() == 0


def test_strict_start_flag_does_not_change_nonconcurrent_mode():
    clock = [0.0]
    pacer = Pacer(3, 3, strict_start_interval=True, now=lambda: clock[0])
    pacer.next_interval = lambda: 3
    first = pacer.try_acquire("a")
    assert first is not None
    assert pacer.minimum_wait("different-key") == 3
    assert pacer.try_acquire("different-key") is None
    first.release()


async def test_strict_competing_legacy_waiters_recheck_each_actual_start():
    clock = [0.0]
    resume = asyncio.Event()
    sleeping = asyncio.Event()
    blocked_again = asyncio.Event()

    async def sleep(_seconds):
        if clock[0] < 3:
            sleeping.set()
            await resume.wait()
        else:
            blocked_again.set()
            await asyncio.Future()

    pacer = Pacer(3, 3, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=3, window_seconds=60, max_requests_per_window=6,
                  now=lambda: clock[0], sleep=sleep)
    pacer.next_interval = lambda: 3
    first = pacer.try_acquire("uid")
    assert first is not None
    pending = [asyncio.create_task(pacer.wait_turn("uid")) for _ in range(2)]
    await sleeping.wait()
    await asyncio.sleep(0)
    assert pacer.running("uid") == 1 and pacer._starts["uid"] == [0]
    clock[0] = 3
    resume.set()
    await blocked_again.wait()
    assert sum(task.done() for task in pending) == 1
    assert pacer.running("uid") == 2 and pacer._starts["uid"] == [0, 3]
    assert pacer.minimum_wait("uid") == 3
    assert pacer.try_acquire("uid") is None
    for task in pending:
        if task.done():
            await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert pacer._waiters == {}
    pacer.release("uid")
    first.release()
    assert pacer.running("uid") == 0 and pacer._starts["uid"] == [0, 3]


async def test_strict_legacy_cancel_after_start_only_releases_its_legacy_slot():
    pacer = Pacer(0, 0, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=2, window_seconds=60, max_requests_per_window=6)
    owned = pacer.try_acquire("uid")
    assert owned is not None
    admitted = asyncio.Event()

    async def request():
        await pacer.wait_turn("uid")
        try:
            admitted.set()
            await asyncio.Future()
        finally:
            pacer.release("uid")

    pending = asyncio.create_task(request())
    await admitted.wait()
    assert pacer.running("uid") == 2 and pacer._owned_counts == {"uid": 1}
    assert len(pacer._starts["uid"]) == 2
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert pacer.running("uid") == 1 and not owned.released
    assert pacer._owned_counts == {"uid": 1} and pacer._leases == {owned}
    assert len(pacer._starts["uid"]) == 2
    pacer.release("uid")
    assert pacer.running("uid") == 1
    owned.release()
    assert pacer.running("uid") == 0 and pacer._waiters == {}


async def test_strict_legacy_interval_exception_never_takes_someone_elses_slot():
    clock = [0.0]
    pacer = Pacer(3, 3, allow_concurrent=True, strict_start_interval=True,
                  max_concurrency=2, window_seconds=60, max_requests_per_window=6,
                  now=lambda: clock[0])
    owned = pacer.try_acquire("uid")
    assert owned is not None
    before = (dict(pacer._inflight), list(pacer._starts["uid"]), dict(pacer._owned_counts))
    clock[0] = 10

    def fail_interval():
        raise RuntimeError("failed random interval")

    pacer.next_interval = fail_interval
    with pytest.raises(RuntimeError, match="failed random interval"):
        await pacer.wait_turn("uid")
    assert before == (pacer._inflight, pacer._starts["uid"], pacer._owned_counts)
    assert pacer._leases == {owned} and pacer._waiters == {}
    pacer.release("uid")
    assert pacer.running("uid") == 1
    owned.release()
    assert pacer.running("uid") == 0
