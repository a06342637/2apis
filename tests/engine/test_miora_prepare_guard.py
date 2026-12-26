"""Actual Executor HTTP routes must persist local preparation isolation in both modes."""
from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.engine.executor import Executor, ExecutorDeps, NoHealthyCredential, _failure_type
from src.engine.scheduler import ErrorOutcome, Scheduler
from src.provider.base import ErrKind
from src.provider.miora.client import MioraHTTPError, MioraPrepareUnavailable
from tests.engine.test_miora_credit_refusal import _chat_request, _execute, _setup_engine
from tests.provider.miora.test_runtime_confirmation import api as api


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("count", [1, 2])
async def test_prepare_guard_http_route_persists_and_excludes_current_candidate(
    memory_repo, stream, count,
):
    executor, credentials, db, provider, ids, uids, tables = _setup_engine(memory_repo, count=count)
    until = int(time.time()) + 300
    provider.failures[uids[0]] = MioraPrepareUnavailable(until)
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    req = _chat_request(f"prepare-guard-{stream}-{count}")
    if count == 1 and not stream:
        with pytest.raises(NoHealthyCredential):
            await _execute(executor, stream, req, **scope)
    else:
        result = await _execute(executor, stream, req, **scope)
        if count == 2:
            if stream:
                assert f"reply from {uids[1]}".encode() in result
            else:
                assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"
        else:
            assert b"no_healthy_credential" in result or b"upstream_error" in result
    assert provider.calls == uids
    assert provider.probes == []
    candidate = next(c for c in credentials.list_all() if c["id"] == ids[0])
    assert candidate["cooling_until"] >= until
    assert candidate["cooling_kind"] == "soft" and candidate["enabled"] == 1
    assert db.connect().execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 1
    assert _failure_type(ErrKind.SOFT, provider.failures[uids[0]]) == "upstream_error"


@pytest.mark.parametrize("existing", [None, 1200, 1500])
@pytest.mark.parametrize("local", [False, True])
def test_note_error_merges_only_precise_local_type_without_faking_retry_at(existing, local):
    saved = []
    hints = []
    outcome = ErrorOutcome(cooling_until=existing, cooling_kind="soft")
    credentials = SimpleNamespace(save_error=lambda cid, value: saved.append((cid, value)))

    class StubScheduler(Scheduler):
        def note_error(self, *args, **kwargs):
            hints.append(kwargs["retry_at"])
            return replace(outcome)

    executor = Executor(ExecutorDeps(
        providers={}, credentials=credentials, scheduler=StubScheduler()))
    executor._candidate_or_none = lambda *_args: None
    executor._model_scope = lambda *_args: ""
    error = MioraPrepareUnavailable(1300) if local else MioraHTTPError(502, b"ordinary")
    # An arbitrary HTTP error with the same attribute must not acquire local-guard semantics.
    error.local_retry_until = 1300
    assert not executor._note_upstream_error(
        "credential", ErrKind.SOFT, "miora", "model", error,
        username="alice", started=time.monotonic())
    assert saved[0][1].cooling_until == (1300 if local else existing)
    assert hints == [None]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("count", [1, 2])
async def test_actual_miora_prepare_failure_is_persisted_with_zero_prompt(
    memory_repo, api, stream, count,
):
    from src.provider.base import Model
    from src.provider.miora.credential import MioraCredential
    from tests.provider.miora.test_runtime_confirmation import EFFORT_FAILURE

    executor, credentials, _db, provider, ids, uids, tables = _setup_engine(
        memory_repo, count=count)
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = True
    original_stream = provider.stream_chat

    async def actual_stream(data, payload, model):
        if data["uid"] != uids[0]:
            async for event in original_stream(data, payload, model):
                yield event
            return
        provider.calls.append(data["uid"])
        credential = MioraCredential(uid=data["uid"], access_token="synthetic")
        account = api.client._account(credential)
        account.models = [Model(id=model)]
        account.selections = {model: (model, "pro")}
        async for event in api.client.stream_chat(credential, payload, model):
            yield event

    provider.stream_chat = actual_stream
    req = _chat_request(f"actual-prepare-{stream}-{count}")
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    if count == 1 and not stream:
        with pytest.raises(NoHealthyCredential):
            await _execute(executor, stream, req, **scope)
    else:
        result = await _execute(executor, stream, req, **scope)
        if count == 2:
            if stream:
                assert f"reply from {uids[1]}".encode() in result
            else:
                assert result["choices"][0]["message"]["content"] == f"reply from {uids[1]}"
    assert provider.calls == uids
    assert len(api.writes("update-effort")) == 2
    assert not api.writes("sessions") and not api.writes("runtimes")
    account = next(a for a in api.client._accounts.values() if a.identity != "")
    row = next(c for c in credentials.list_all() if c["id"] == ids[0])
    assert row["cooling_until"] >= account.prepare_blocked_until
    assert row["cooling_kind"] == "soft"


@pytest.mark.parametrize("stream", [False, True])
async def test_late_alias_guard_hit_persists_fixed_deadline_not_default_soft_extension(
    memory_repo, api, stream, monkeypatch,
):
    from src.provider.base import Model
    from src.provider.miora import client as mod
    from src.provider.miora.credential import MioraCredential
    from tests.provider.miora.test_runtime_confirmation import EFFORT_FAILURE

    clock = [1000]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    executor, credentials, _db, provider, ids, uids, tables = _setup_engine(memory_repo, count=1)
    api.failure = (502, EFFORT_FAILURE)
    api.persistent = True

    async def actual_stream(data, payload, model):
        credential = MioraCredential(uid=data["uid"], access_token="synthetic")
        account = api.client._account(credential)
        account.models = [Model(id=model)]
        account.selections = {model: (model, "pro")}
        async for event in api.client.stream_chat(credential, payload, model):
            yield event

    provider.stream_chat = actual_stream
    req = _chat_request(f"late-alias-first-{stream}")
    scope = {"username": "alice", "credential_ids": tuple(ids), "credential_models": tables}
    if stream:
        await _execute(executor, True, req, **scope)
    else:
        with pytest.raises(NoHealthyCredential):
            await _execute(executor, False, req, **scope)
    requests = list(api.requests)
    alias = credentials.add(provider="miora", credential_data={"uid": uids[0]}, nickname="alias")
    clock[0] = 1295
    req2 = _chat_request(f"late-alias-second-{stream}")
    scope2 = {"username": "alice", "credential_ids": (alias,),
              "credential_models": {alias: tables[ids[0]]}}
    if stream:
        await _execute(executor, True, req2, **scope2)
    else:
        with pytest.raises(NoHealthyCredential):
            await _execute(executor, False, req2, **scope2)
    assert api.requests == requests
    row = next(c for c in credentials.list_all() if c["id"] == alias)
    assert row["cooling_until"] == 1300


@pytest.mark.parametrize("now", [1000, 1295])
@pytest.mark.parametrize("existing", [None, 1300, 1500])
def test_repo_retains_real_longer_protection_but_guard_never_renews_soft_deadline(
    memory_repo, now, existing, monkeypatch,
):
    import src.engine.executor as mod

    monkeypatch.setattr(mod.time, "time", lambda: now)
    executor, credentials, _db, _provider, ids, _uids, _tables = _setup_engine(memory_repo, count=1)
    if existing is not None:
        credentials.save_error(ids[0], ErrorOutcome(
            cooling_until=existing, cooling_kind="restricted", err_count=2))
    executor._note_upstream_error(ids[0], ErrKind.SOFT, "miora", "kimi-k3.1-pro",
                                  MioraPrepareUnavailable(1300), username="alice",
                                  started=time.monotonic())
    row = next(c for c in credentials.list_all() if c["id"] == ids[0])
    assert row["cooling_until"] == max(existing or 0, 1300)
    assert row["cooling_kind"] == ("restricted" if existing is not None else "soft")
