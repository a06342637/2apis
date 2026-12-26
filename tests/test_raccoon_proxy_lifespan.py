"""Exercise standalone proxy lifespan without bypassing build_app's platform gate."""

from __future__ import annotations

import asyncio
import threading

import pytest

from src import main


class Service:
    def __init__(self):
        self.events = []
        self.thread_ids = []
        self.started = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.failure = False

    def start(self):
        self.events.append("start")
        self.thread_ids.append(threading.get_ident())
        self.started.set()
        if self.failure:
            raise ValueError("offline startup failure")

    def maintain(self):
        self.events.append("maintain")
        self.thread_ids.append(threading.get_ident())
        self.entered.set()
        assert self.release.wait(5)

    def begin_close(self):
        self.events.append("closing")

    def stop(self):
        self.events.append("stop")
        self.thread_ids.append(threading.get_ident())


async def test_proxy_lifespan_owns_single_worker_and_marks_closing_before_stop(monkeypatch):
    monkeypatch.setattr(main, "MAINTENANCE_INTERVAL", 0)
    service = Service()
    service.release.set()
    event_loop_thread = threading.get_ident()
    async with main._raccoon_proxy_lifespan(service):
        assert await asyncio.to_thread(service.entered.wait, 5)
        workers = [t for t in asyncio.all_tasks() if t.get_name() == "raccoon:ssh-maintain"]
        assert len(workers) == 1
    assert service.events[0] == "start"
    assert service.events.index("closing") < service.events.index("stop")
    assert service.events[-1] == "stop"
    assert all(identity != event_loop_thread for identity in service.thread_ids)
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "raccoon:ssh-maintain"]


async def test_proxy_lifespan_failure_cleans_up_before_worker_creation():
    service = Service()
    service.failure = True
    with pytest.raises(ValueError, match="offline startup failure"):
        async with main._raccoon_proxy_lifespan(service):
            pytest.fail("startup failure must not yield")
    assert service.events == ["start", "closing", "stop"]


async def test_proxy_shutdown_cancels_await_not_the_running_connection(monkeypatch):
    monkeypatch.setattr(main, "MAINTENANCE_INTERVAL", 0)
    service = Service()
    async with main._raccoon_proxy_lifespan(service):
        assert await asyncio.to_thread(service.entered.wait, 5)
    assert service.events[-2:] == ["closing", "stop"]
    # The real service's generation/closing gate discards this late result.
    service.release.set()


async def test_proxy_worker_failure_still_stops_service(monkeypatch):
    monkeypatch.setattr(main, "MAINTENANCE_INTERVAL", 0)
    service = Service()

    def fail():
        service.entered.set()
        raise ValueError("offline worker failure")

    service.maintain = fail
    with pytest.raises(ValueError, match="offline worker failure"):
        async with main._raccoon_proxy_lifespan(service):
            worker = next(t for t in asyncio.all_tasks() if t.get_name() == "raccoon:ssh-maintain")
            assert await asyncio.to_thread(service.entered.wait, 5)
            with pytest.raises(ValueError, match="offline worker failure"):
                await worker
    assert service.events[-2:] == ["closing", "stop"]


async def test_proxy_cancelled_startup_closes_and_late_thread_finishes():
    service = Service()

    def wait_start():
        service.started.set()
        assert service.release.wait(5)

    service.start = wait_start

    async def run():
        async with main._raccoon_proxy_lifespan(service):
            pytest.fail("cancelled startup must not yield")

    task = asyncio.create_task(run())
    assert await asyncio.to_thread(service.started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.events == ["closing", "stop"]
    service.release.set()
