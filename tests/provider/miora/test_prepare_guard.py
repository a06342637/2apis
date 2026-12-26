"""Offline known-effort isolation: same runtime revalidation, never a fake fresh ID."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

from src.provider.base import ErrKind
from src.provider.miora import client as mod
from src.provider.miora.client import MioraHTTPError, MioraPrepareUnavailable
from src.provider.miora.credential import MioraCredential
from tests.provider.miora.test_runtime_confirmation import EFFORT_FAILURE
from tests.provider.miora.test_runtime_confirmation import api as api


async def test_bad_same_runtime_sets_fixed_guard_without_prompt_or_session(
    api, monkeypatch, caplog,
):
    clock = [1000]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = True
    caplog.set_level(logging.INFO)
    with pytest.raises(MioraPrepareUnavailable) as caught:
        await api.prepare()
    assert caught.value.kind() is ErrKind.SOFT
    assert caught.value.local_retry_until == 1300
    assert caught.value.retry_at is None
    account = api.client._account(api.credential)
    assert account.runtime_id == "shared-runtime"
    assert len(api.writes("update-effort")) == 2
    assert not api.writes("sessions") and not api.writes("runtimes")
    requests = list(api.requests)
    for now in (1001, 1200, 1299):
        clock[0] = now
        with pytest.raises(MioraPrepareUnavailable) as caught:
            await api.prepare()
        assert caught.value.local_retry_until == 1300
    assert api.requests == requests
    assert "source=local_prepare_guard" in caplog.text
    provider_logs = "\n".join(r.message for r in caplog.records
                              if r.name.startswith("src.provider.miora"))
    assert "opaque-token" not in provider_logs and "shared-runtime" not in provider_logs


async def test_new_resolved_project_alias_guard_hits_before_any_rest_or_catalog(api, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 1000)
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = True
    with pytest.raises(MioraPrepareUnavailable):
        await api.prepare()
    alias_credential = MioraCredential(uid="real-identity", access_token="other-token",
                                       project_id="shared-project")
    alias = api.client._account(alias_credential)
    requests = list(api.requests)
    with pytest.raises(MioraPrepareUnavailable):
        await api.prepare(alias_credential)
    with pytest.raises(MioraPrepareUnavailable):
        await api.client.fetch_models(alias_credential)
    assert api.requests == requests
    assert alias.runtime_id == ""
    # The locked public entry also guards before catalogue, pacing callback and prompt.
    called = []
    api.client.before_inference = lambda: called.append(True)
    async with api.client._account_turn(alias):
        with pytest.raises(MioraPrepareUnavailable):
            _ = [e async for e in api.client.stream_chat_locked(
                alias_credential, {"messages": []}, "model", alias)]
    assert not called and api.requests == requests


@pytest.mark.parametrize("recovered", [False, True])
async def test_ttl_half_open_under_existing_identity_lock(api, monkeypatch, recovered):
    clock = [1000]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = True
    with pytest.raises(MioraPrepareUnavailable):
        await api.prepare()
    account = api.client._account(api.credential)
    alias = api.client._account(MioraCredential(uid="real-identity", access_token="other-token",
                                               project_id="shared-project"))
    api.client._set_prepare_guard(account, 1300)
    clock[0] = 1300
    before = len(api.writes("update-effort"))
    if recovered:
        api.failure = None
        await api.prepare()
        assert account.prepare_blocked_until == alias.prepare_blocked_until == 0
        assert len(api.writes("update-effort")) == before + 1
    else:
        results = await asyncio.gather(api.prepare(), api.prepare(), return_exceptions=True)
        assert all(isinstance(e, MioraPrepareUnavailable) for e in results)
        assert {e.local_retry_until for e in results} == {1600}
        assert len(api.writes("update-effort")) == before + 2
        assert account.prepare_blocked_until == alias.prepare_blocked_until == 1600


async def test_half_open_cancellation_does_not_clear_or_extend_guard(api, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 1300)
    account = api.client._account(api.credential)
    account.prepare_blocked_until = 1300
    started = asyncio.Event()

    async def cancelled_runtime(_credential, _account):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(api.client, "_runtime", cancelled_runtime)
    task = asyncio.create_task(api.prepare())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert account.prepare_blocked_until == 1300
    assert not account.lock.locked() and not api.requests


@pytest.mark.parametrize("stage", ["update-effort", "session", "update-subagent-models"])
@pytest.mark.parametrize("changes", [
    {"code": 10106}, {"code": True}, {"message": "other failure"},
    {"taskCreated": True}, {"taskCreated": "false"}, {},
])
def test_exact_known_failure_filter(stage, changes):
    error = MioraHTTPError(502, json.dumps(EFFORT_FAILURE | changes).encode())
    assert mod._is_known_effort_failure(error, stage) is (
        stage == "update-effort" and not changes)


@pytest.mark.parametrize("status", [400, 409, 500, 502])
def test_exact_failure_status_filter(status):
    error = MioraHTTPError(status, json.dumps(EFFORT_FAILURE).encode())
    assert mod._is_known_effort_failure(error, "update-effort") is (status in (400, 502))


async def test_guard_is_not_shared_with_other_project_or_identity(api, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 1000)
    account = api.client._account(api.credential)
    account.project_id = "shared-project"
    account.runtime_id = "shared-runtime"
    account.prepare_blocked_until = 1300
    for uid, project in (("real-identity", "different-project"),
                         ("different-identity", "shared-project")):
        other = api.client._account(MioraCredential(
            uid=uid, access_token="test", project_id=project))
        api.client._check_prepare_guard(other)
    # Runtime aliases are covered even if their project reference is not yet resolved.
    alias = api.client._account(MioraCredential(
        uid="real-identity", access_token="test", project_id=""))
    assert alias is account
    alias2 = mod._Account(identity=account.identity, runtime_id=account.runtime_id)
    api.client._accounts["fixture-runtime-alias"] = alias2
    with pytest.raises(MioraPrepareUnavailable):
        api.client._check_prepare_guard(alias2)


async def test_first_known_failure_can_recover_without_guard(api):
    api.failure = (502, EFFORT_FAILURE)
    await api.prepare()
    assert api.client._account(api.credential).prepare_blocked_until == 0
    assert len(api.writes("update-effort")) == 2 and len(api.writes("sessions")) == 1


async def test_mixed_prepare_failures_do_not_isolate(api):
    seen = []
    original = api.client._request

    async def request(*args, **kwargs):
        if args[2].endswith("update-effort"):
            seen.append(True)
            raise MioraHTTPError(400, b"set effort failed" if len(seen) == 1 else json.dumps(
                EFFORT_FAILURE).encode())
        return await original(*args, **kwargs)

    api.client._request = request
    with pytest.raises(MioraHTTPError):
        await api.prepare()
    assert len(seen) == 2
    assert api.client._account(api.credential).prepare_blocked_until == 0


async def test_unknown_project_alias_uses_conservative_identity_guard_without_discovery(
    api, monkeypatch,
):
    clock = [1000]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    explicit = MioraCredential(
        uid="real-identity", access_token="test", project_id="shared-project")
    account = api.client._account(explicit)
    account.prepare_blocked_until = 1300
    default = api.client._account(api.credential)
    assert default.project_id == ""
    with pytest.raises(MioraPrepareUnavailable) as caught:
        await api.prepare()
    assert caught.value.local_retry_until == 1300 and not api.requests
    assert default.project_id == "" and default.prepare_blocked_until == 0
    # A known different project and another identity are not covered by this policy.
    different = MioraCredential(uid="real-identity", access_token="test", project_id="different")
    await api.prepare(different)
    other = api.client._account(MioraCredential(uid="other", access_token="test"))
    api.client._check_prepare_guard(other)
    clock[0] = 1300
    await api.prepare()
    assert default.project_id == "shared-project" and account.prepare_blocked_until == 0


async def test_guard_entries_remain_subject_to_existing_bounded_cache(api, monkeypatch):
    monkeypatch.setattr(mod, "MAX_ACCOUNTS", 1)
    old = api.client._account(api.credential)
    old.prepare_blocked_until = 9999999999
    current = MioraCredential(uid="other", access_token="test")
    async with api.client._using_account(current):
        assert len(api.client._accounts) == 1
        assert old not in api.client._accounts.values()
        assert old.identity not in api.client._identity_locks


@pytest.mark.parametrize("changes", [{"failed": False}, {"data": {}}, {"httpStatus": 409}])
async def test_second_outer_502_must_still_match_exact_observed_envelope(api, changes):
    original = api.client._request
    failures = []

    async def request(*args, **kwargs):
        if args[2].endswith("update-effort"):
            body = EFFORT_FAILURE if not failures else EFFORT_FAILURE | changes
            failures.append(True)
            raise MioraHTTPError(502, json.dumps(body).encode())
        return await original(*args, **kwargs)

    api.client._request = request
    with pytest.raises(MioraHTTPError) as caught:
        await api.prepare()
    assert not isinstance(caught.value, MioraPrepareUnavailable)
    assert len(failures) == 2 and not api.writes("sessions")
    assert api.client._account(api.credential).prepare_blocked_until == 0
