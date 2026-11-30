"""Re-extraction through the account endpoints, with isolated data and fake upstreams."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api import admin_auth, admin_credentials, authorize
from src.api.credential_login import replace_credential
from src.auth.users import DbUserStore
from src.compat.openai.request import InvalidRequest
from src.config import Settings
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import AuditRepository, CredentialRepository, UserRepository
from src.provider.auth_state import AuthStateStore
from src.provider.base import AuthFlow, AuthResult, AuthSession, UpstreamProtocolViolation
from src.provider.miora import MioraProvider
from src.provider.miora.client import MioraClient
from src.provider.trae.callback import login_trace_id
from src.tasks.maintenance import MaintenanceQueue
from src.tasks.refresh import RefreshTask
from src.tasks.runner import TaskRunner
from src.webapp.handlers import register_exception_handlers
from tests.api.test_api_key_reveal import headers
from tests.api.test_miora_integration import token
from tests.helpers.constants import SECRET


@pytest.fixture
async def account_api():
    db = Database(":memory:")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    user_repo = UserRepository(db)
    user_repo.create("alice", "unused", role="admin")
    user_repo.create("viewer", "unused")
    providers = {"miora": MioraProvider(),
                 "zen": SimpleNamespace(import_credential=lambda raw: {}),
                 "trae": SimpleNamespace(start_auth=Mock(return_value=AuthSession(
                     AuthFlow.CALLBACK, "device:machine", "https://example.com", None, None)),
                     complete_callback=AsyncMock(return_value={"uid": "same", "token": "new"})),
                 "qoder": SimpleNamespace(import_credential=lambda raw: raw)}
    maintenance = MaintenanceQueue(concurrency=lambda: 1, backlog=lambda: 0)
    pacer = SimpleNamespace(wait_turn=AsyncMock())
    refresh = RefreshTask(credentials, providers, skew_seconds=0,
                          maintenance=maintenance, pacer=pacer)
    services = SimpleNamespace(settings=Settings(_env_file=None, APP_SECRET=SECRET),
        users=DbUserStore(user_repo), credentials=credentials, registry=providers,
        upstream_auth={}, schedule_probe=Mock(), audit=AuditRepository(db))
    app = FastAPI()
    app.state.services = services
    app.state.pending_callbacks = {}
    app.state.callback_replacements = {}
    app.state.task_runner = SimpleNamespace(refresh_credential_now=lambda cid:
        TaskRunner.refresh_credential_now(SimpleNamespace(_refresh=refresh), cid))
    for module in (admin_auth, admin_credentials, authorize):
        app.include_router(module.create_router(services))
    register_exception_handlers(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver", headers=headers()) as client:
        yield client, app, services, refresh, maintenance
    db.close()


def add(services, provider, data=None):
    return services.credentials.add(provider=provider, credential_data=data or {},
                                    nickname="original", tags=["original"])


def url(cid, action="credential"):
    return f"/api/credentials/{cid}/{action}"


@pytest.mark.parametrize("status", [200, 401, 500])
async def test_miora_refresh_rotates_selected_row(account_api, status):
    client, _, services, _, _ = account_api
    old = {"access_token": token("same", "old"), "refresh_token": "old-refresh",
           "uid": "same", "project_id": "project"}
    fresh = token("same", "new", exp=int(time.time()) + 86400)
    cid = add(services, "miora", old)
    other = add(services, "miora", old)
    services.credentials.set_enabled(cid, False)
    services.credentials.mark_relogin_required(cid, "stale")

    def upstream(request):
        assert request.url.path == "/api/auth/refresh-token"
        assert request.content == b'{"refresh_token":"old-refresh"}'
        return httpx.Response(status, json={"access_token": fresh, "refresh_token": "rotated"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as short:
        services.registry["miora"].client = MioraClient(short_client=short)
        response = await client.post(url(cid, "refresh"))
    assert response.status_code == (200 if status == 200 else 400)
    assert fresh not in response.text and "old-refresh" not in response.text
    assert services.credentials.credential_data(other) == old
    row = next(row for row in services.credentials.list_all() if row["id"] == cid)
    assert (row["nickname"], row["tags"], row["enabled"]) == ("original", ["original"], 0)
    if status == 200:
        data = services.credentials.credential_data(cid)
        assert (data["access_token"], data["refresh_token"], data["project_id"]) == (
            fresh, "rotated", "project")
        assert row["disabled"] == 0
        services.schedule_probe.assert_called_once_with(cid)
    else:
        assert services.credentials.credential_data(cid) == old
        services.schedule_probe.assert_not_called()


async def test_manual_routes_validate_target_provider_and_payload(account_api, monkeypatch):
    client, _, services, refresh, maintenance = account_api
    miora = add(services, "miora", {"access_token": "old", "uid": "same", "project_id": "p"})
    zen = add(services, "zen")
    assert (await client.post(url("absent", "refresh"))).status_code == 400
    assert (await client.post(url(zen, "refresh"))).status_code == 400
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    assert (await client.put(url("absent"), json={})).status_code == 400
    assert (await client.put(url(zen), json={"provider": "miora"})).status_code == 400
    for data in ({}, "invalid"):
        assert (await client.put(url(miora), json={"provider": "miora",
                                                  "credential": data})).status_code == 400
    assert (await client.put(url(zen), json={"provider": "zen",
                                            "credential": {"api_key": "fake"}})).status_code == 400
    other = {"provider": "miora", "credential": {"access_token": token("other", "new")}}
    assert (await client.put(url(miora), json=other)).status_code == 400
    same = {"provider": "miora", "credential": {"access_token": token("same", "new")}}
    assert (await client.put(url(miora), json=same)).json() == {"ok": True}
    assert services.credentials.credential_data(miora)["project_id"] == "p"
    async with maintenance.slot("miora", miora, "probe"):
        assert (await client.post(url(miora, "refresh"))).status_code == 503
    await refresh.drain()
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    refresh.resume()
    unrotatable = SimpleNamespace(refresh_token="ticket", is_oauth=False)
    mock_provider = SimpleNamespace(refresh=AsyncMock(),
                                    import_credential=services.registry["miora"].import_credential,
                                    credential_from=Mock(return_value=unrotatable))
    monkeypatch.setitem(services.registry, "miora", mock_provider)
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    unrotatable.is_oauth = True
    unrotatable.dpop_private_jwk = {}
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    unrotatable.dpop_private_jwk = {"test": "value"}
    mock_provider.refresh.return_value = {"access_token": "rotated"}
    monkeypatch.setattr(services.credentials, "merge_login_credential", Mock(return_value=False))
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    assert (await client.put(url(miora), json=same)).status_code == 400
    monkeypatch.setattr(services.credentials, "credential_data", Mock(return_value=None))
    assert (await client.post(url(miora, "refresh"))).status_code == 400
    assert (await client.put(url(miora), json=same)).status_code == 400


async def test_replacement_lock_and_account_local_settings(account_api):
    _, _, services, refresh, _ = account_api
    repo = services.credentials
    data = {"uid": "same", "web_cookie": "saved", "access_token": "old"}
    cid = add(services, "qoder", data)
    async with repo.edit_lock(cid):
        update = asyncio.create_task(replace_credential(services, cid, "qoder",
                                        {"uid": "same", "access_token": "new"}, oauth=True))
        await asyncio.sleep(0)
        assert not update.done()
    await update
    assert repo.credential_data(cid) == {**data, "access_token": "new"}
    with pytest.raises(InvalidRequest, match="渠道不匹配"):
        await replace_credential(services, cid, "trae", {"uid": "same"})
    with pytest.raises(InvalidRequest, match="未提供"):
        await replace_credential(services, cid, "qoder", {"access_token": "unlinked"}, oauth=True)
    refresh._pacer = None
    services.registry["qoder"] = SimpleNamespace(
        credential_from=lambda raw: SimpleNamespace(refresh_token="test"),
        refresh=AsyncMock(return_value={"access_token": "rotated"}))
    await refresh.refresh_now(cid)
    assert repo.credential_data(cid)["access_token"] == "rotated"


async def test_oauth_reservation_is_bound_to_the_selected_row(account_api):
    client, _, services, _, _ = account_api
    old = {"uid": "same", "access_token": "old"}
    first, second = (add(services, "qoder", old) for _ in range(2))
    store = AuthStateStore[str](60)

    async def start(owner):
        return AuthSession(AuthFlow.POLL, store.begin(owner, "test"), "https://example.com", 5)

    async def finish(state, owner):
        if not store.consume(state, owner):
            raise UpstreamProtocolViolation("invalid reservation")
        return AuthResult({"uid": "same", "access_token": "new"}, "upstream nickname")

    async def complete(_link, state, owner):
        return await finish(state, owner)

    services.upstream_auth["qoder"] = SimpleNamespace(start=start, poll=finish, store=store,
                                                       complete_callback=complete)
    root = "/api/auth/upstream/"
    request = {"provider": "qoder", "credential_id": first}
    wrong_provider = await client.post(root + "start", json={**request, "provider": "trae"})
    assert wrong_provider.status_code == 400
    for action in ("poll", "complete"):
        started = await client.post(root + "start", json=request)
        payload = {**request, "state": started.json()["state"], "url": "https://example.com"}
        wrong_target = {**payload, "credential_id": second}
        cancelled = await client.post(root + "cancel", json=wrong_target)
        assert cancelled.json() == {"cancelled": False}
        assert (await client.post(root + action, json=wrong_target)).status_code == 400
        assert (await client.post(root + action, json=payload)).json()["credential_id"] == first
    assert services.credentials.credential_data(first)["access_token"] == "new"
    assert services.credentials.nickname_of(first) == "original"
    assert services.credentials.credential_data(second) == old


@pytest.mark.parametrize("outcome", ["success", "mismatch", "protocol", "pasted", "pasted-mismatch",
                                      "revoked", "disabled", "expired", "cancel"])
async def test_trae_callback_replacement_reports_result(account_api, outcome):
    client, app, services, _, _ = account_api
    old = {"uid": "same", "token": "old"}
    cid = add(services, "trae", old)
    root = "/api/auth/upstream/"
    request = {"provider": "trae", "credential_id": cid}
    assert (await client.post(root + "poll", json=request)).status_code == 400
    started = await client.post(root + "start", json=request)
    payload = {**request, "state": started.json()["state"]}
    assert (await client.post(root + "poll", json=payload)).json() == {"status": "pending"}
    for wrong in ({"provider": "zen"}, {"state": "wrong"}, {"credential_id": "wrong"}):
        assert (await client.post(root + "poll", json={**payload, **wrong})).status_code == 400
    handler = services.registry["trae"].complete_callback
    if outcome in {"mismatch", "pasted-mismatch"}:
        handler.return_value = {"uid": "different", "token": "new"}
    if outcome == "protocol":
        handler.side_effect = UpstreamProtocolViolation("bad callback")
    callback = f"/authorize?refreshToken=fake&loginTraceID={login_trace_id('device', 'machine')}"
    if outcome.startswith("pasted"):
        raw = "http://testserver" + callback
        assert (await client.post(root + "complete", json={**payload, "credential_id": "",
                                                            "url": raw})).status_code == 400
        result = await client.post(root + "complete", json={**payload, "url": raw})
    elif outcome in {"revoked", "disabled"}:
        users = services.users._repo
        if outcome == "revoked":
            users.update_role("alice", "operator")
        else:
            users.set_enabled("alice", False)
        result = await client.get(callback)
        assert result.status_code == 400
        handler.assert_not_called()
        return
    elif outcome == "expired":
        app.state.callback_replacements["alice"].started_at -= 601
        assert (await client.post(root + "poll", json=payload)).status_code == 400
        return
    elif outcome == "cancel":
        assert (await client.post(root + "cancel", json=payload)).json() == {"cancelled": True}
        assert (await client.post(root + "poll", json=payload)).status_code == 400
        return
    else:
        result = await client.get(callback)
    updated = outcome in {"success", "pasted"}
    assert result.status_code == (200 if updated else 400), result.text
    polled = await client.post(root + "poll", json=payload)
    assert polled.status_code == result.status_code
    assert services.credentials.credential_data(cid)["token"] == ("new" if updated else "old")
    assert len(services.credentials.list_all()) == 1


async def test_account_writes_require_operator_and_same_origin(account_api):
    client, _, services, _, _ = account_api
    cid = add(services, "miora", {"access_token": "old"})
    payload = {"provider": "miora", "credential": {"access_token": "new"}}
    assert (await client.post(url(cid, "refresh"), headers=headers("viewer"))).status_code == 403
    assert (await client.put(url(cid), json=payload, headers=headers("viewer"))).status_code == 403
    cross_origin = {"Origin": "https://elsewhere.example"}
    assert (await client.post(url(cid, "refresh"), headers=cross_origin)).status_code == 403
    assert (await client.put(url(cid), json=payload, headers=cross_origin)).status_code == 403
    assert services.credentials.credential_data(cid) == {"access_token": "old"}


async def test_manual_replacement_for_legacy_account_without_uid(account_api):
    client, _, services, _, _ = account_api
    cid = add(services, "miora", {"access_token": "previous", "project_id": "kept"})
    payload = {"provider": "miora", "credential": {"access_token": token("same", "new")}}
    response = await client.put(url(cid), json=payload)
    assert response.json() == {"ok": True}
    assert services.credentials.credential_data(cid)["project_id"] == "kept"
    assert services.credentials.credential_data(cid)["uid"] == "same"
