"""Maintenance admission stress and overload/lifecycle contracts (no upstream)."""

import asyncio
from types import SimpleNamespace

import pytest

from src.engine.scheduler import Candidate
from src.tasks.activity import ActivityTask
from src.tasks.checkin import CheckinTask
from src.tasks.growth import GrowthTask
from src.tasks.maintenance import MaintenanceBusy, MaintenanceQueue, background_slot
from src.tasks.quota_probe import QuotaProbeTask
from src.tasks.refresh import RefreshTask


async def test_five_hundred_simultaneous_accounts_use_bounded_slots(caplog):
    queue = MaintenanceQueue()
    active = set()
    maximum = 0
    started = []
    gate = asyncio.Event()

    async def work(number):
        nonlocal maximum
        channel = "one" if number < 499 else "two"
        async with queue.slot(channel, str(number), "refresh"):
            assert channel not in active
            active.add(channel)
            started.append(number)
            maximum = max(maximum, len(active))
            await gate.wait()
            active.remove(channel)

    with caplog.at_level("INFO", logger="src.tasks.maintenance"):
        tasks = [asyncio.create_task(work(i)) for i in range(500)]
        await asyncio.sleep(0)
        assert started == [0, 499]
        state = queue.snapshot()
        assert state["by_kind"] == {"refresh": {"waiting": 498, "running": 2}}
        gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert started[2:] == list(range(1, 499))
    assert maximum == 2 and queue.snapshot()["released"] == 500
    assert queue.snapshot()["running"] == queue.snapshot()["waiting"] == 0
    assert "维护任务排队" in caplog.text and "维护队列已清空" in caplog.text


async def test_full_channel_backlog_does_not_reject_work_that_can_start():
    queue = MaintenanceQueue(backlog=lambda: 1)
    entered = asyncio.Event()

    async def wait_for_channel():
        async with queue.slot("busy", "second", "refresh"):
            entered.set()

    async with queue.slot("busy", "first", "refresh"):
        waiting = asyncio.create_task(wait_for_channel())
        await asyncio.sleep(0)
        with pytest.raises(MaintenanceBusy):
            async with queue.slot("busy", "third", "refresh"):
                pytest.fail("the full queue admitted another waiter")
        async with queue.slot("idle", "fourth", "checkin"):
            assert queue.snapshot()["running"] == 2
            assert queue.snapshot()["waiting"] == 1
            assert not entered.is_set()
    await asyncio.wait_for(waiting, 5)
    assert entered.is_set()


async def test_hot_limits_account_serialization_and_cancelled_waiters(caplog):
    limit = 1
    queue = MaintenanceQueue(lambda: limit, lambda: 8, lambda: 3)
    gate = asyncio.Event()
    entered = []

    async def work(account, kind):
        async with queue.slot("channel", account, kind):
            entered.append(kind)
            await gate.wait()

    first, next_same, other, cancelled = [asyncio.create_task(work(*args)) for args in (
        ("same", "refresh"), ("same", "checkin"), ("other", "probe"), ("late", "cancel"),
    )]
    await asyncio.sleep(0)
    for _ in range(2):
        async with background_slot(queue, "channel", "rejected", "extra") as admitted:
            assert admitted is False
    cancelled.cancel()
    limit = 3
    queue.admit_waiters()  # cancelled future is still in the waiting set until its owner resumes
    await asyncio.sleep(0)
    assert entered == ["refresh", "probe"]
    assert queue.snapshot()["waiting"] == 1
    limit = 1
    queue.admit_waiters()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert entered == ["refresh", "probe"]
    gate.set()
    await asyncio.gather(next_same, other)
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert entered == ["refresh", "probe", "checkin"]
    assert queue.snapshot()["rejected"] == queue.snapshot()["cancelled"] == 2
    assert caplog.text.count("维护队列已满") == 1


async def test_background_slot_passes_operation_errors_and_releases_admission():
    queue = MaintenanceQueue()
    with pytest.raises(MaintenanceBusy, match="稍后重试"):
        async with background_slot(queue, "channel", "account", "probe") as admitted:
            assert admitted
            raise MaintenanceBusy()
    assert queue.snapshot()["running"] == 0
    assert queue.snapshot()["released"] == 1
    async with background_slot(None, "channel", "account", "probe") as admitted:
        assert admitted


@pytest.mark.parametrize("kind", ["probe", "checkin", "growth", "activity", "refresh"])
async def test_background_tasks_defer_on_overflow(kind):
    queue = MaintenanceQueue(lambda: 1, lambda: 1, lambda: 1)
    repo = SimpleNamespace(candidates=lambda: [Candidate("target", "channel")],
                           is_checkin_paused=lambda _: False,
                           credential_data=lambda _: {"uid": "fixture"})
    provider = SimpleNamespace(checkin_scope=lambda _: "fixture",
                               activity_scope=lambda _: "fixture", growth=object(),
                               credential_from=lambda _: SimpleNamespace(
                                   needs_refresh=lambda *_: True))
    providers = {"channel": provider}
    match kind:
        case "probe":
            task = QuotaProbeTask(repo, providers, maintenance=queue)
        case "checkin":
            task = CheckinTask(repo, providers, maintenance=queue)
        case "growth":
            task = GrowthTask(repo, providers, None, maintenance=queue)
        case "activity":
            task = ActivityTask(repo, providers, maintenance=queue)
        case _:
            task = RefreshTask(repo, providers, skew_seconds=1, maintenance=queue)

    async def hold():
        async with queue.slot("channel", "first", "checkin"):
            pass

    async with queue.slot("channel", "active", "checkin"):
        waiting = asyncio.create_task(hold())
        await asyncio.sleep(0)
        report = await task.run_once()
        assert report.skipped == 1 and report.attempted == report.failed == 0
    await waiting
    assert queue.snapshot()["rejected"] == 1


@pytest.mark.parametrize("kind", ["probe", "checkin", "growth", "activity"])
async def test_background_tasks_recheck_account_after_queue_wait(kind):
    queue = MaintenanceQueue(lambda: 1, lambda: 1)
    repo = SimpleNamespace(candidates=lambda: [Candidate("target", "channel")],
                           is_checkin_paused=lambda _: False,
                           maintenance_allowed=lambda _: False)
    providers = {"channel": SimpleNamespace(checkin_scope=lambda _: "scope", growth=object())}
    tasks = {"probe": QuotaProbeTask(repo, providers, maintenance=queue),
             "checkin": CheckinTask(repo, providers, maintenance=queue),
             "growth": GrowthTask(repo, providers, None, maintenance=queue),
             "activity": ActivityTask(repo, providers, maintenance=queue)}
    async with queue.slot("channel", "active", "refresh"):
        waiting = asyncio.create_task(tasks[kind].run_once())
        await asyncio.sleep(0)
        assert queue.snapshot()["waiting"] == 1
    report = await waiting
    assert report.skipped == 1 and report.attempted == 0


def test_probe_backlog_logs_only_checkpoints(caplog):
    queue = MaintenanceQueue()
    with caplog.at_level("INFO", logger="src.tasks.maintenance"):
        for count in (0, 1, 2, 100, 101):
            queue.note_probe_backlog(count)
    assert queue.snapshot()["pending_probes"] == 101
    assert len(caplog.records) == 3
