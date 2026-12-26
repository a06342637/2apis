"""Real REST adapter regressions: aliases and revalidation may share one runtime ID."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from src.provider.miora import client as mod
from src.provider.miora.client import MioraClient, MioraHTTPError
from src.provider.miora.credential import MioraCredential

LINK = {"url": "https://test.sandbox.cloudstudio.club/acp", "token": "opaque-ticket"}
EFFORT_FAILURE = {
    "code": 10005, "failed": True, "data": None, "message": "set effort failed",
    "httpStatus": 400, "timestamp": 1798300955754, "taskCreated": False,
}
SESSION_CONFLICT = {
    "code": 10005, "failed": True, "data": None,
    "message": 'Runtime API HTTP error 409: {"code":10106,"msg":"session already exists",'
               '"requestId":"secret-request-id"}',
    "httpStatus": 500, "timestamp": 1798301544519, "taskCreated": False,
}


class RuntimeAPI:
    def __init__(self, monkeypatch):
        self.requests = []
        self.runtime_id = "shared-runtime"
        self.detail = "ok"
        self.failure = None
        self.failure_stage = "update-effort"
        self.persistent = False
        self.failures = 0
        self.on_write = None
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.client = MioraClient(short_client=self.http)
        self.credential = MioraCredential(uid="real-identity", access_token="opaque-token")

        async def public(host):
            assert host == "test.sandbox.cloudstudio.club"

        monkeypatch.setattr(mod, "ensure_public_host", public)

    def handle(self, request):
        stage = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((request.method, stage, json.loads(request.content or b"null")))
        if (request.method == "POST" and stage in {"update-effort", "update-subagent-models"}
                and self.on_write is not None):
            self.on_write(stage)
        if (stage == self.failure_stage and self.failure is not None
                and (self.persistent or self.failures == 0)):
            self.failures += 1
            return httpx.Response(self.failure[0], json=self.failure[1])
        if stage == "list":
            data = {"list": [{"title": mod.PROJECT_TITLE, "id": "shared-project"}]}
        elif "/by-project/" in request.url.path:
            data = {"runtimeId": self.runtime_id}
        elif request.method == "GET":
            if self.detail == "404":
                return httpx.Response(404, json={})
            data = {"links": {"acpLink": LINK}} if self.detail == "ok" else {"links": {}}
        elif stage == "runtimes":
            data = {"id": self.runtime_id, "links": {"acpLink": LINK}}
            self.detail = "ok"
        elif stage == "sessions":
            data = {"sessionId": f"isolated-{len(self.requests)}"}
        else:
            data = {}
        return httpx.Response(200, json={"code": 0, "data": data})

    async def prepare(self, credential=None, *, effort="high", tier="pro"):
        credential = credential or self.credential
        account = self.client._account(credential)
        async with self.client._account_turn(account):
            return await self.client._prepare_turn(
                credential, account, {"reasoning_effort": effort}, tier,
            )

    def writes(self, stage):
        return [body for method, name, body in self.requests if method == "POST" and name == stage]


@pytest.fixture
async def api(monkeypatch):
    api = RuntimeAPI(monkeypatch)
    try:
        yield api
    finally:
        await api.http.aclose()


@pytest.mark.parametrize("configuration", ["effort", "tier"])
async def test_auto_explicit_auto_configuration_is_reconfirmed(api, configuration):
    explicit = MioraCredential(uid="real-identity", access_token="other-token",
                               project_id="shared-project")
    await api.prepare()
    await api.prepare(explicit, effort="medium" if configuration == "effort" else "high",
                      tier="standard" if configuration == "tier" else "pro")
    await api.prepare()
    stage = "update-effort" if configuration == "effort" else "update-subagent-models"
    key = "effort" if configuration == "effort" else "tierKey"
    assert [body[key] for body in api.writes(stage)] == (
        ["high", "medium", "high"] if configuration == "effort" else ["pro", "standard", "pro"]
    )
    # A repeated confirmed configuration does not add writes, but sessions stay isolated.
    writes = list(api.requests)
    await api.prepare()
    assert [name for _, name, _ in api.requests[len(writes):]] == ["shared-runtime", "sessions"]
    assert len(api.writes("sessions")) == 4


@pytest.mark.parametrize("detail", ["404", "no-link"])
async def test_missing_runtime_detail_recreates_same_id_and_invalidates_aliases(api, detail):
    await api.prepare()
    account = api.client._account(api.credential)
    alias = api.client._account(MioraCredential(uid="real-identity", access_token="other",
                                               project_id="shared-project"))
    alias.runtime_id = account.runtime_id
    alias.catalog_session_id = "stale-catalog"
    alias.applied_tier, alias.applied_effort = account.applied_tier, account.applied_effort
    account.catalog_session_id = "also-stale"
    api.detail = detail
    await api.prepare()
    assert account.runtime_id == "shared-runtime"
    assert account.catalog_session_id == alias.catalog_session_id == ""
    assert alias.runtime_id == ""
    assert alias.applied_tier == alias.applied_effort == ("", "")
    assert len(api.writes("update-effort")) == len(api.writes("update-subagent-models")) == 2


def test_invalidation_keeps_other_identity_runtime_lock_and_users():
    client = MioraClient()
    account = client._account(MioraCredential(uid="a", access_token="a"))
    alias = client._account(MioraCredential(uid="a", access_token="a", project_id="p"))
    other_runtime = client._account(MioraCredential(uid="a", access_token="a", project_id="q"))
    other_identity = client._account(MioraCredential(uid="b", access_token="b"))
    for item in (account, alias, other_runtime, other_identity):
        item.runtime_id = "shared" if item is not other_runtime else "different"
        item.applied_tier = (item.runtime_id, "pro")
        item.applied_effort = (item.runtime_id, "high")
        item.catalog_session_id = "catalog"
        item.users = 1
    client._invalidate_confirmation(account, tier=False)
    assert account.applied_tier == alias.applied_tier == ("shared", "pro")
    assert account.applied_effort == alias.applied_effort == ("", "")
    client._invalidate_runtime(account)
    assert alias.runtime_id == account.runtime_id == ""
    assert account.lock is alias.lock and account.users == alias.users == 1
    for item in (other_runtime, other_identity):
        assert item.catalog_session_id == "catalog"
        assert item.applied_effort == (item.runtime_id, "high")
    # An account with no runtime must not invalidate every idle alias of its identity.
    alias.catalog_session_id = "keep"
    client._invalidate_runtime(account)
    assert alias.catalog_session_id == "keep"


@pytest.mark.parametrize("stage", ["update-subagent-models", "update-effort"])
@pytest.mark.parametrize("failure", ["400", "timeout", "cancel"])
async def test_write_revokes_old_alias_confirmation_before_failure(api, stage, failure):
    await api.prepare()
    account = api.client._account(api.credential)
    alias = api.client._account(MioraCredential(uid="real-identity", access_token="other",
                                               project_id="shared-project"))
    alias.runtime_id = account.runtime_id
    alias.applied_tier, alias.applied_effort = account.applied_tier, account.applied_effort
    api.failure_stage = stage
    api.failure = (400, {"message": "ordinary error"})
    api.persistent = True
    exception = {"400": MioraHTTPError, "timeout": httpx.ReadTimeout,
                 "cancel": asyncio.CancelledError}[failure]

    def on_write(current_stage):
        assert current_stage == stage
        assert account.applied_effort == alias.applied_effort == ("", "")
        if stage == "update-subagent-models":
            assert account.applied_tier == alias.applied_tier == ("", "")
        if failure != "400":
            raise exception("control-plane failure")

    api.on_write = on_write
    with pytest.raises(exception):
        await api.prepare(effort="medium", tier="standard" if stage != "update-effort" else "pro")
    assert account.applied_effort == alias.applied_effort == ("", "")
    assert len(api.writes("sessions")) == 1


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("new_runtime", [False, True])
async def test_observed_effort_wrapper_revalidates_once_before_session(
    api, persistent, new_runtime,
):
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = persistent
    original = api.handle

    def handle(request):
        response = original(request)
        if new_runtime and api.failures:
            api.runtime_id = "replacement-runtime"
        return response

    api.http._transport = httpx.MockTransport(handle)
    if persistent:
        with pytest.raises(MioraHTTPError) as caught:
            await api.prepare()
        assert caught.value.status == 502
        assert json.loads(caught.value.body) == EFFORT_FAILURE
        assert caught.value.prepare_stage == "update-effort"
        assert api.client._account(api.credential).runtime_id == ""
    else:
        await api.prepare()
        assert api.client._account(api.credential).runtime_id == (
            "replacement-runtime" if new_runtime else "shared-runtime"
        )
    assert len(api.writes("update-effort")) == 2
    assert len(api.writes("sessions")) == (0 if persistent else 1)
    assert sum(name == "shared-project" for _, name, _ in api.requests) == 2


@pytest.mark.parametrize("stage", ["update-subagent-models", "update-effort", "sessions"])
async def test_observed_session_conflict_is_attributed_not_retried(api, stage, caplog):
    api.failure_stage = stage
    api.failure = (500, SESSION_CONFLICT)
    api.persistent = True
    with pytest.raises(MioraHTTPError) as caught:
        await api.prepare()
    assert caught.value.prepare_stage == ("session" if stage == "sessions" else stage)
    assert caught.value.status == 500
    assert api.failures == 1
    assert "session_conflict=True" in caplog.text
    assert "business_code=10005" in caplog.text
    assert "secret-request-id" not in caplog.text
    assert "opaque-token" not in caplog.text and "opaque-ticket" not in caplog.text
    assert len(api.writes("sessions")) == (1 if stage == "sessions" else 0)


@pytest.mark.parametrize("stage", ["update-subagent-models", "sessions"])
async def test_observed_effort_wrapper_does_not_retry_wrong_stage(api, stage):
    api.failure_stage = stage
    api.failure = (502, EFFORT_FAILURE)
    with pytest.raises(MioraHTTPError):
        await api.prepare()
    assert api.failures == 1


@pytest.mark.parametrize(("status", "body"), [
    (400, {"message": "ordinary 400"}), (409, {"message": "session already exists"}),
    (503, EFFORT_FAILURE), (502, {**EFFORT_FAILURE, "taskCreated": True}),
    (502, {**EFFORT_FAILURE, "taskCreated": None}),
    (502, {**EFFORT_FAILURE, "httpStatus": "400"}),
    (502, {**EFFORT_FAILURE, "code": "10005"}),
    (502, {**EFFORT_FAILURE, "code": 10106}),
    (502, {**EFFORT_FAILURE, "failed": False}),
    (502, {**EFFORT_FAILURE, "data": {"message": "set effort failed"}}),
    (502, {**EFFORT_FAILURE, "message": "unknown failure"}),
    (502, {"cause": EFFORT_FAILURE}),
])
async def test_unknown_wrappers_and_ordinary_errors_do_not_retry(api, status, body):
    api.failure = (status, body)
    with pytest.raises(MioraHTTPError):
        await api.prepare()
    assert api.failures == 1 and not api.writes("sessions")


@pytest.mark.parametrize("body", [b"x" * 8193, b"invalid-json", b"[]", b"[" * 1500])
def test_error_decoder_rejects_unbounded_unknown_or_invalid_envelopes(body):
    assert mod._prepare_error_data(body) == {}


@pytest.mark.parametrize(("data", "expected"), [
    ({}, (None, None, None, False)),
    ({"httpStatus": True, "code": True, "taskCreated": 1}, (None, None, None, False)),
    ({"httpStatus": 399, "code": 12, "taskCreated": False}, (None, None, False, False)),
    ({"httpStatus": 600, "code": 10106, "taskCreated": True}, (None, 10106, True, False)),
    ({"httpStatus": 409, "code": 10005, "message": "Runtime API HTTP error 409: nope"},
     (409, 10005, None, False)),
    ({"message": 'Runtime API HTTP error 409: {"code":"10106"}'}, (None, None, None, False)),
    ({"message": 'Runtime API HTTP error 409: {"code":10005}'}, (None, None, None, False)),
])
def test_prepare_diagnostics_use_only_safe_typed_allowlisted_values(data, expected):
    assert mod._prepare_error_diagnostic(data) == expected


async def test_same_configuration_alias_reuses_only_successful_confirmation(api):
    explicit = MioraCredential(uid="real-identity", access_token="other-token",
                               project_id="shared-project")
    await api.prepare()
    await api.prepare(explicit)
    assert len(api.writes("update-effort")) == 1
    assert len(api.writes("update-subagent-models")) == 1
    assert len(api.writes("sessions")) == 2
    account = api.client._account(explicit)
    assert account.applied_tier == ("shared-runtime", "pro")
    assert account.applied_effort == ("shared-runtime", "high")


async def test_incomplete_observed_wrapper_without_data_is_not_retried(api):
    api.failure = (502, {key: value for key, value in EFFORT_FAILURE.items() if key != "data"})
    with pytest.raises(MioraHTTPError):
        await api.prepare()
    assert api.failures == 1


def test_unpaired_unicode_in_diagnostic_does_not_hide_upstream_error():
    data = {"message": "Runtime API HTTP error 409: " + chr(0xD800)}
    assert mod._prepare_error_diagnostic(data) == (None, None, None, False)
