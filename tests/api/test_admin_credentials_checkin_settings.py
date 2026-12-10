"""账号停签的管理 API：真实权限、SQLite 与单条/批量维护，不连接上游。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api.admin_credentials import create_router
from src.audit.actions import ACTION_CREDENTIAL_CHECKIN_SETTINGS, ACTION_LABELS, ACTIONS
from src.auth.users import DbUserStore
from src.config import Settings
from src.db.limits import LimitsRepository
from src.db.repo import AuditRepository, CheckinEventRepository, UserRepository
from src.provider.base import CheckinResult, Quota
from src.tasks.maintenance import MaintenanceQueue
from src.webapp.handlers import register_exception_handlers
from tests.api.test_api_key_reveal import headers
from tests.helpers.constants import SECRET

PREFIX = "/api/credentials"
PROVIDER = "raccoon"


@pytest.fixture
async def checkin_app(memory_repo):
    credentials, db = memory_repo
    users = UserRepository(db)
    for name, role in [("alice", "admin"), ("operator", "operator"), ("viewer", "viewer")]:
        users.create(name, "unused-hash", role=role, now=1)
    paused = credentials.add(provider=PROVIDER, credential_data={"uid": "first"})
    other = credentials.add(provider=PROVIDER, credential_data={"uid": "other"})
    unsupported = credentials.add(provider="zen", credential_data={})
    provider = SimpleNamespace(
        checkin=AsyncMock(return_value=CheckinResult(ok=True, credit=5)),
        checkin_status=AsyncMock(return_value={"checked_in": True}),
        probe_quota=AsyncMock(return_value=Quota(remaining=10, total=20)),
    )
    probes = []
    services = SimpleNamespace(
        settings=Settings(_env_file=None, APP_SECRET=SECRET),
        users=DbUserStore(users), credentials=credentials, registry={PROVIDER: provider},
        schedule_probe=probes.append, pending_quota_probes=set(), limits=LimitsRepository(db),
        audit=AuditRepository(db), checkin_events=CheckinEventRepository(db),
        maintenance=MaintenanceQueue(),
    )
    app = FastAPI()
    app.state.services = services
    app.include_router(create_router(services))
    register_exception_handlers(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver", headers=headers()) as client:
        yield SimpleNamespace(client=client, services=services, provider=provider,
                              paused=paused, other=other, unsupported=unsupported, probes=probes)


async def set_paused(fixture, paused, **kwargs):
    response = await fixture.client.put(
        f"{PREFIX}/{fixture.paused}/checkin-settings", json={"paused": paused}, **kwargs)
    assert response.status_code == 200, response.text
    assert response.json() == {"checkin_paused": paused}


async def test_stop_resume_is_persisted_audited_and_does_not_disable_account(checkin_app):
    fixture = checkin_app
    services = fixture.services
    cid = fixture.paused
    await set_paused(fixture, True, headers=headers("operator"))
    assert services.credentials.is_checkin_paused(cid)
    selectable = services.credentials.candidates(selectable_only=True)
    assert cid in {row.credential_id for row in selectable}
    response = await fixture.client.get(PREFIX)
    rows = {row["id"]: row for row in response.json()["credentials"]}
    assert rows[cid]["checkin_paused"] is True and rows[cid]["enabled"] == 1
    assert rows[fixture.other]["checkin_paused"] is False
    assert fixture.probes == []
    fixture.provider.checkin.assert_not_awaited()

    # Purely read-only status/history and a normal quota probe are still available.
    assert (await fixture.client.get(f"{PREFIX}/{cid}/checkin")).json() == {
        "status": {"checked_in": True}}
    assert (await fixture.client.get(f"{PREFIX}/{cid}/checkin-events")).json() == {"events": []}
    assert (await fixture.client.post(f"{PREFIX}/{cid}/probe")).json()["probed"] is True
    batch = await fixture.client.post(f"{PREFIX}/batch", json={"action": "probe", "ids": [cid]})
    assert batch.json()["succeeded"] == 1 and "skipped" not in batch.json()

    await set_paused(fixture, False)
    assert not services.credentials.is_checkin_paused(cid)
    assert (await fixture.client.post(f"{PREFIX}/{cid}/checkin")).json()["ok"] is True
    assert fixture.probes == [cid]
    fixture.provider.checkin.assert_awaited_once_with({"uid": "first"})
    assert ACTION_CREDENTIAL_CHECKIN_SETTINGS in ACTIONS
    assert ACTION_LABELS[ACTION_CREDENTIAL_CHECKIN_SETTINGS] == "启停签到"
    audits = services.audit.query(action=ACTION_CREDENTIAL_CHECKIN_SETTINGS)
    assert {(row["actor"], row["target"], row["detail"]) for row in audits} == {
        ("operator", cid, "停止签到"), ("alice", cid, "恢复签到")}


@pytest.mark.parametrize("payload", [{}, {"paused": "false"}, {"paused": 0}, {"paused": None}])
async def test_pause_requires_explicit_boolean(checkin_app, payload):
    fixture = checkin_app
    response = await fixture.client.put(f"{PREFIX}/{fixture.paused}/checkin-settings", json=payload)
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "paused must be a boolean"
    assert not fixture.services.credentials.is_checkin_paused(fixture.paused)
    assert fixture.services.audit.query() == []


async def test_pause_rejects_missing_or_unsupported_account(checkin_app):
    fixture = checkin_app
    for cid, message in [("missing", "credential not found"),
                         (fixture.unsupported, "credential does not support checkin")]:
        response = await fixture.client.put(
            f"{PREFIX}/{cid}/checkin-settings", json={"paused": True})
        assert response.status_code == 400
        assert response.json()["error"]["message"] == message
    assert fixture.services.audit.query() == []


@pytest.mark.parametrize("request_headers", [headers("viewer"), headers(Origin="https://else.invalid")])
async def test_pause_checks_role_and_csrf(checkin_app, request_headers):
    fixture = checkin_app
    response = await fixture.client.put(f"{PREFIX}/{fixture.paused}/checkin-settings",
                                        json={"paused": True}, headers=request_headers)
    assert response.status_code == 403
    assert not fixture.services.credentials.is_checkin_paused(fixture.paused)
    assert fixture.services.audit.query() == []


async def test_paused_checkin_never_calls_provider_and_batch_reports_skip(checkin_app):
    fixture = checkin_app
    await set_paused(fixture, True)
    paused = fixture.paused
    response = await fixture.client.post(f"{PREFIX}/{paused}/checkin")
    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert message == "该账号已停止签到，请先恢复签到。"
    batch = await fixture.client.post(f"{PREFIX}/batch",
        json={"action": "checkin", "ids": [paused, fixture.other]})
    assert batch.status_code == 200, batch.text
    summary = batch.json()
    assert (summary["succeeded"], summary["failed"], summary["skipped"]) == (1, 0, 1)
    assert summary["results"][0] == {"id": paused, "ok": False, "skipped": True, "error": message}
    assert summary["results"][1]["ok"] is True and summary["results"][1]["id"] == fixture.other
    fixture.provider.checkin.assert_awaited_once_with({"uid": "other"})
    assert fixture.services.checkin_events.recent(paused) == []


@pytest.mark.parametrize("batch", [False, True])
async def test_checkin_rechecks_pause_after_queue_admission(checkin_app, batch):
    fixture = checkin_app
    cid = fixture.paused
    queue = fixture.services.maintenance
    async with (asyncio.timeout(3), asyncio.TaskGroup() as group,
                queue.slot(PROVIDER, cid, "quota_probe")):
        request = (fixture.client.post(f"{PREFIX}/batch", json={"action": "checkin", "ids": [cid]})
                   if batch else fixture.client.post(f"{PREFIX}/{cid}/checkin"))
        pending = group.create_task(request)
        while queue.snapshot()["waiting"] == 0:
            await asyncio.sleep(0)
        await set_paused(fixture, True)
    response = pending.result()
    if batch:
        assert response.status_code == 200, response.text
        assert response.json()["skipped"] == 1
    else:
        assert response.status_code == 400 and "已停止签到" in response.json()["error"]["message"]
    fixture.provider.checkin.assert_not_awaited()
    assert queue.snapshot()["running"] == queue.snapshot()["waiting"] == 0
