import asyncio
import json

import pytest

from src.api import admin_credentials
from src.provider.base import CheckinResult, Quota
from src.tasks.maintenance import MaintenanceQueue
from tests.api.test_admin_credentials_batch import _add
from tests.api.test_admin_credentials_batch import batch_app as batch_app
from tests.helpers.startup import wait_for_startup


def test_queue_limits_hot_update_and_log_category(batch_app):
    app, client = batch_app
    snapshot = client.get('/api/tasks').json()['maintenance_queue']
    assert (snapshot['concurrency'], snapshot['per_channel'], snapshot['capacity']) == (2, 1, 1024)
    invalid = {"values": {"maintenance_concurrency": 0}}
    assert client.put("/api/settings", json=invalid).status_code == 400
    update = {'maintenance_concurrency': 3, 'maintenance_per_channel': 2,
              'maintenance_backlog': 256}
    assert client.put('/api/settings', json={'values': update}).status_code == 200
    snapshot = client.get('/api/tasks').json()['maintenance_queue']
    assert (snapshot['concurrency'], snapshot['per_channel'], snapshot['capacity']) == (3, 2, 256)
    app.state.log_buffer.append(level='INFO', logger_name='src.tasks.maintenance',
                                message='队列测试标记')
    # Use the memory-backed endpoint for this test; persistence is covered separately.
    app.state.services.log_repo = None
    lines = client.get('/api/logs', params={'category': 'maintenance-queue'}).json()['lines']
    assert [line['message'] for line in lines] == ['队列测试标记']


def test_maintenance_overload_is_not_a_credential_failure(batch_app, monkeypatch):
    app, client = batch_app
    cid = _add(app)
    queue = MaintenanceQueue(lambda: 1, lambda: 1, lambda: 1)
    monkeypatch.setattr(app.state.services, 'maintenance', queue)
    ready = asyncio.Event()
    release = asyncio.Event()

    async def occupy(identity, entered=None):
        async with queue.slot('codebuddy', identity, 'refresh'):
            if entered is not None:
                entered.set()
            await release.wait()

    first = client.portal.start_task_soon(occupy, 'first', ready)
    client.portal.call(ready.wait)
    second = client.portal.start_task_soon(occupy, 'second')

    async def wait_for_queued():
        async with asyncio.timeout(3):
            while queue.snapshot()['waiting'] != 1:
                await asyncio.sleep(0)

    try:
        client.portal.call(wait_for_queued)
        response = client.post(f'/api/credentials/{cid}/probe')
        assert response.status_code == 503 and response.headers['Retry-After'] == '30'
        assert response.json()['error']['code'] == 'maintenance_queue_full'
        body = {"action": "checkin", "ids": [cid]}
        batch = client.post("/api/credentials/batch", json=body).json()
        assert batch['failed'] == 1 and '队列已满' in batch['results'][0]['error']
        row = app.state.credentials.candidates()[0]
        assert row.health is None and not row.disabled and row.err_count == 0
    finally:
        client.portal.call(release.set)
        first.result(timeout=5)
        second.result(timeout=5)


def test_instant_probe_backlog_has_one_worker_and_defers_overflow(batch_app, monkeypatch):
    app, client = batch_app
    service = app.state.services
    def provider_of(cid):
        if cid == "2":
            raise RuntimeError("temporary repository error")
        return "codebuddy"

    monkeypatch.setattr(service.credentials, "provider_of", provider_of)
    monkeypatch.setattr(service.credentials, "credential_data", lambda cid: {"id": cid})
    monkeypatch.setattr(service.credentials, "maintenance_allowed", lambda _cid: True)
    completed = []
    monkeypatch.setattr(service.credentials, "save_quota", lambda cid, _: completed.append(cid))
    assert client.put("/api/settings", json={"values": {"maintenance_backlog": 16}}).is_success

    async def block(data):
        assert data["id"] not in completed
        return Quota(remaining=7, total=10, probed_at=1)

    monkeypatch.setattr(app.state.executor._deps.providers["codebuddy"], "probe_quota", block)

    async def submit_and_drain():
        # Submit in one event-loop tick, without giving a per-account task time to start.
        for n in range(500):
            service.schedule_probe(str(n))
        status = service.maintenance.snapshot()
        assert status["pending_probes"] == 16 and status["rejected"] == 484
        assert service.pending_quota_probes == {str(n) for n in range(16)}
        assert len(app.state.pending_probes) == 1
        await asyncio.wait_for(app.state.pending_probes[0], timeout=10)
        assert service.maintenance.snapshot()["pending_probes"] == 0
        assert not service.pending_quota_probes

    client.portal.call(submit_and_drain)
    assert completed == [str(n) for n in range(16) if n != 2]


def test_instant_probe_defers_when_shared_queue_is_full(batch_app, monkeypatch):
    app, client = batch_app
    wait_for_startup(app, client)
    service = app.state.services
    queue = service.maintenance
    cid = _add(app)
    provider = service.registry["codebuddy"]
    assert client.put("/api/settings", json={"values": {"maintenance_backlog": 16}}).is_success

    async def exercise():
        async def waiting_job(index):
            async with queue.slot("codebuddy", f"queued-{index}", "checkin"):
                pass

        async with queue.slot("codebuddy", "first", "refresh"):
            jobs = [asyncio.create_task(waiting_job(i)) for i in range(queue.capacity)]
            try:
                await asyncio.sleep(0)
                assert queue.snapshot()["waiting"] == 16
                service.schedule_probe(cid)
                await asyncio.wait_for(app.state.pending_probes[0], timeout=5)
                assert queue.snapshot()["rejected"] == 1
                assert cid not in service.pending_quota_probes
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)

    def unexpected_failure(_cid):
        pytest.fail("maintenance overload must not mark the credential probe as failed")

    monkeypatch.setattr(service.credentials, "mark_probe_failed", unexpected_failure)
    client.portal.call(exercise)
    assert provider.probed == []
    row = service.credentials.candidates()[0]
    assert row.health is None and not row.disabled and row.err_count == 0


@pytest.mark.parametrize(("action", "stop", "reason"), [
    ("probe", "deadline", "本批维护等待超时，未执行"),
    ("checkin", "disconnect", "客户端已断开，未执行"),
    ("probe", "before_admission", "客户端已断开，未执行"),
])
def test_batch_stops_waiters_and_later_waves_without_cancelling_active(
        batch_app, monkeypatch, action, stop, reason):
    app, client = batch_app
    wait_for_startup(app, client)
    service = app.state.services
    queue = service.maintenance
    tokens = [f"batch-{i}" for i in range(admin_credentials.BATCH_CONCURRENCY + 2)]
    ids = [service.credentials.add(provider="codebuddy", credential_data={"bearer_token": token})
           for token in tokens]
    called = []
    completed = []

    async def exercise():
        started, release, disconnected = asyncio.Event(), asyncio.Event(), asyncio.Event()
        messages = []
        provider = service.registry["codebuddy"]

        async def upstream(data):
            token = data["bearer_token"]
            called.append(token)
            started.set()
            await release.wait()
            completed.append(token)
            if action == "probe":
                return Quota(remaining=7, total=10, probed_at=1)
            return CheckinResult(ok=True, credit=12)

        monkeypatch.setattr(provider, "probe_quota" if action == "probe" else "checkin", upstream)
        if stop == "deadline":
            monkeypatch.setattr(admin_credentials, "BATCH_ADMISSION_BUDGET_SECONDS", 1)

        session = client.cookies["coding2api_session"]
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/api/credentials/batch", "query_string": b"",
            "server": ("testserver", 80), "client": ("127.0.0.1", 1),
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                        (b"cookie", f"coding2api_session={session}".encode())],
        }
        inbound = [{"type": "http.request", "more_body": False,
                    "body": json.dumps({"action": action, "ids": ids}).encode()}]

        async def receive():
            if inbound:
                return inbound.pop()
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        if stop == "before_admission":
            # Make the already-observed disconnect immediately available to the
            # watcher, before the first wave's scheduled child tasks are polled.
            async def already_disconnected():
                return {"type": "http.disconnect"}

            monkeypatch.setattr(admin_credentials.Request, "receive",
                                property(lambda _request: already_disconnected))
        task = asyncio.create_task(app(scope, receive, send))
        try:
            async with asyncio.timeout(5):
                if stop == "before_admission":
                    await task
                    assert not called and not completed
                    result = json.loads(b"".join(m["body"] for m in messages[1:]))
                    assert result["results"] == [
                        {"id": cid, "ok": False, "error": reason} for cid in ids
                    ]
                    assert queue.snapshot()["released"] == 0
                    return
                await started.wait()
                while queue.snapshot()["waiting"] != admin_credentials.BATCH_CONCURRENCY - 1:
                    await asyncio.sleep(0)
                if stop == "disconnect":
                    disconnected.set()
                while queue.snapshot()["waiting"]:
                    await asyncio.sleep(0.005)
                assert queue.snapshot()["running"] == 1
                assert called == tokens[:1] and not completed and not task.done()
                release.set()
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert queue.snapshot()["running"] == queue.snapshot()["waiting"] == 0
        assert called == completed == tokens[:1]
        assert messages[0]["status"] == 200
        result = json.loads(b"".join(m["body"] for m in messages[1:]))
        assert result.keys() == {"action", "total", "succeeded", "failed", "results"}
        assert result["action"] == action and result["total"] == len(ids)
        assert (result["succeeded"], result["failed"]) == (1, len(ids) - 1)
        first, *unstarted = result["results"]
        assert first["id"] == ids[0] and first["ok"]
        assert unstarted == [{"id": cid, "ok": False, "error": reason} for cid in ids[1:]]
        if action == "probe":
            remaining = {row.credential_id: row.quota_remaining
                         for row in service.credentials.candidates()}
            assert [remaining[cid] for cid in ids] == [7, *([None] * (len(ids) - 1))]
        else:
            events = service.checkin_events.recent(ids[0])
            assert len(events) == 1 and events[0]["ok"] == 1 and events[0]["trigger"] == "manual"
            assert not any(service.checkin_events.recent(cid) for cid in ids[1:])

    client.portal.call(exercise)
