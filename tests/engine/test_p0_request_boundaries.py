"""P0: preserve client effort and stop denied requests inside their channel scope."""
from __future__ import annotations

import time

import pytest

from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.engine.executor import Executor, ExecutorDeps, _restricted_summary
from src.engine.model_resolver import resolve
from src.engine.scheduler import Scheduler
from src.provider.base import (
    ErrKind,
    Event,
    EventKind,
    Quota,
    UpstreamAccessDenied,
    UpstreamIncompleteResponse,
)
from src.provider.raccoon.client import UpstreamHTTPError


class _Collector:
    def __init__(self):
        self.events = []

    def record(self, **fields):
        self.events.append(fields)


class _Provider:
    def __init__(self, failure=None):
        self.failure = failure
        self.calls = []
        self.probes = []
        self.closed = 0

    async def probe_quota(self, data):
        self.probes.append(data["uid"])
        return Quota(remaining=100, total=100, probed_at=int(time.time()))

    async def stream_chat(self, data, payload, model):
        self.calls.append((data["uid"], dict(payload), model))
        try:
            if isinstance(self.failure, Event):
                yield self.failure
                return
            if self.failure is not None:
                raise self.failure
            yield Event(kind=EventKind.CONTENT, content="ok")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")
        finally:
            self.closed += 1


def _engine(repo, channel, failure, *, aliases=None, fallback_groups=None):
    credentials, _db = repo
    providers = {channel: _Provider(failure), "generic": _Provider()}
    ids = [credentials.add(provider=channel, credential_data={"uid": str(i)})
           for i in range(2)]
    credentials.add(provider="generic", credential_data={"uid": "foreign"})
    for cid in ids:
        credentials.save_quota(cid, Quota(remaining=100, total=100,
                                         probed_at=int(time.time())))
    stats = _Collector()
    executor = Executor(ExecutorDeps(
        providers=providers, credentials=credentials, scheduler=Scheduler(),
        default_model="deepseek-v4.1-flash-1214", stats=stats,
        model_aliases=aliases, fallback_groups=fallback_groups,
    ))
    return executor, providers, stats, ids


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("effort", ["high", "xhigh", "max"])
@pytest.mark.parametrize("case", ["access", "refusal", "effort", "effort_event"])
async def test_denial_preserves_effort_and_does_not_rotate_or_cross_key_channel(
    memory_repo, stream, effort, case,
):
    channel = "miora" if case == "refusal" else "raccoon"
    if case == "access":
        failure = UpstreamAccessDenied("private upstream response", public="access denied (200114)")
        expected = "upstream_access_denied"
    elif case == "refusal":
        failure = UpstreamIncompleteResponse(
            "private refusal content", may_be_credit_exhausted=True,
            retryable_before_output=True, stop_reason="refusal",
        )
        expected = "upstream_refusal"
    else:
        failure = (Event(kind=EventKind.ERROR, error_kind=ErrKind.INVALID,
                         error_message="unsupported reasoning_effort")
                   if case == "effort_event" else UpstreamHTTPError(
                       400, b'{"error":{"message":"unsupported reasoning_effort"}}'))
        expected = "invalid_request"
    executor, providers, stats, ids = _engine(memory_repo, channel, failure)
    request = parse_chat_request({
        "model": "deepseek-v4.1-flash-1214", "stream": stream,
        "reasoning_effort": effort, "messages": [{"role": "user", "content": "test"}],
    })
    scope = {"username": "alice", "provider_binding": channel, "credential_ids": tuple(ids)}
    if stream:
        result = b"".join([frame async for frame in executor.stream(request, **scope)])
        assert expected.encode() in result
        assert b"private" not in result
    else:
        expected_type = InvalidRequest if case.startswith("effort") else type(failure)
        with pytest.raises(expected_type):
            await executor.complete(request, **scope)
    assert len(providers[channel].calls) == 1
    assert providers[channel].calls[0][1]["reasoning_effort"] == effort
    assert providers[channel].closed == 1
    assert providers["generic"].calls == []
    assert request.raw["reasoning_effort"] == effort
    assert len(stats.events) == 1
    assert stats.events[0]["error_type"] == expected
    assert not stats.events[0]["ok"]
    credentials, _db = memory_repo
    for row in credentials.list_all():
        assert row["enabled"] == 1
        assert not row["disabled"]
        assert row["cooling_until"] is None
        assert row["err_count"] == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("channel", ["raccoon", "miora"])
async def test_access_or_refusal_never_uses_configured_foreign_fallback(
    memory_repo, stream, channel,
):
    failure = (UpstreamAccessDenied("access denied") if channel == "raccoon" else
               UpstreamIncompleteResponse("refused", stop_reason="refusal"))
    aliases = {channel: {"original": "original"}, "generic": {"replacement": "replacement"}}
    executor, providers, stats, _ids = _engine(
        memory_repo, channel, failure, aliases=aliases,
        fallback_groups={"fast": ["original", "replacement"]},
    )
    request = parse_chat_request({
        "model": "original", "stream": stream,
        "messages": [{"role": "user", "content": "test"}],
    })
    if stream:
        result = b"".join([frame async for frame in executor.stream(request, username="alice")])
        assert failure.error_code.encode() in result
    else:
        with pytest.raises(type(failure)):
            await executor.complete(request, username="alice")
    assert len(providers[channel].calls) == 1
    assert providers["generic"].calls == []
    assert len(stats.events) == 1


def test_pool_hint_distinguishes_actual_attempts_from_provider_skips(memory_repo):
    credentials, db = memory_repo
    ids = [credentials.add(provider="trae", credential_data={"uid": str(i)}) for i in range(3)]
    db.connect().execute("UPDATE credentials SET cooling_until=? WHERE id=?",
                         (int(time.time()) + 600, ids[1]))
    executor = Executor(ExecutorDeps(providers={"trae": _Provider()}, credentials=credentials,
                                     scheduler=Scheduler()))
    target = resolve("glm-5.2@trae", "glm-5.2")
    with executor._request_scope("glm-5.2"):
        executor._lease(ids[0])
        tried = {ids[0]}
        executor._skip_provider("trae", tried)
        counts = executor._no_pick_breakdown(target, tried)
        assert counts == {"attempted": 1, "cooling": 1, "skipped_by_provider": 1}
        assert "total=3" in executor._pool_hint(target, tried)
        assert "skipped_by_provider=1" in executor._pool_hint(target, tried)
        executor._lease(ids[2])
        assert executor._no_pick_breakdown(target, tried) == {"attempted": 2, "cooling": 1}
        executor._release(ids[0])
        executor._release(ids[2])


def test_refusal_metadata_and_access_denial_use_controlled_errors():
    refusal = UpstreamIncompleteResponse("private content", stop_reason="refusal")
    assert refusal.error_code == "upstream_refusal"
    assert refusal.status_code == 400
    assert "private" not in refusal.public_message
    custom = UpstreamIncompleteResponse("private", public="safe", stop_reason="refusal")
    assert custom.public_message == "safe"
    ordinary = UpstreamIncompleteResponse("incomplete")
    assert ordinary.error_code == "upstream_incomplete_response"
    assert ordinary.status_code == 502
    assert ordinary.stop_reason is None
    denied = UpstreamAccessDenied("safe")
    assert denied.error_code == "upstream_access_denied"
    assert denied.status_code == 403


@pytest.mark.parametrize("code", [200108, 200109, 98765])
def test_restricted_summary_keeps_known_business_code_without_response_body(code):
    failure = UpstreamHTTPError(429, ('{"error":{"code":' + str(code) +
                                    ',"message":"private content"}}').encode())
    result = _restricted_summary(failure)
    assert "private" not in result
    assert "status=429" in result
    assert ("business_code=" in result) == (code in {200108, 200109})


@pytest.mark.parametrize("may_exhaust", [False, True])
async def test_confirmed_refusal_without_credit_exhaustion_never_returns_rotation_plan(
    memory_repo, may_exhaust,
):
    executor, providers, _stats, ids = _engine(memory_repo, "miora", None)
    error = UpstreamIncompleteResponse(
        "refused", may_be_credit_exhausted=may_exhaust,
        retryable_before_output=True, stop_reason="refusal",
    )
    assert await executor._credit_turn_failure(
        error, ids[0], "miora", allow_rotate=True,
    ) is None
    assert len(providers["miora"].probes) == int(may_exhaust)


async def test_real_credit_exhaustion_keeps_existing_credit_protection(memory_repo):
    credentials, _db = memory_repo
    executor, providers, _stats, ids = _engine(memory_repo, "miora", None)
    credentials.save_quota(ids[0], Quota(remaining=0, total=100,
                                       probed_at=int(time.time())))
    error = UpstreamIncompleteResponse(
        "refused", may_be_credit_exhausted=True, stop_reason="refusal",
    )
    result = await executor._credit_turn_failure(error, ids[0], "miora", allow_rotate=True)
    assert result.kind() is ErrKind.CREDIT
    assert providers["miora"].probes == []


def test_attempt_tracking_without_request_scope_keeps_lease_helpers_safe(memory_repo):
    executor, _providers, _stats, ids = _engine(memory_repo, "miora", None)
    executor._lease(ids[0])
    executor._release(ids[0])


@pytest.mark.parametrize("code", [11140, "11140", None, "private-access-token", {}])
def test_restricted_summary_never_echoes_untrusted_non_numeric_code(code):
    error = Event(kind=EventKind.ERROR, error_code=code)
    summary = _restricted_summary(error)
    assert summary == ("code=11140" if code in (11140, "11140") else "kind=Event")
    assert "private" not in summary


@pytest.mark.parametrize("channel", ["raccoon", "miora", "codearts"])
def test_explicit_foreign_channel_never_overrides_key_binding(memory_repo, channel):
    executor, providers, _stats, _ids = _engine(memory_repo, channel, None)
    request = parse_chat_request({
        "model": "original@generic", "messages": [{"role": "user", "content": "test"}],
    })
    with pytest.raises(InvalidRequest, match="restricted"):
        executor.resolve_target(request, provider_binding=channel)
    assert all(provider.calls == [] for provider in providers.values())


@pytest.mark.parametrize("stream", [False, True])
async def test_transient_failure_can_only_rotate_inside_key_channel(memory_repo, stream):
    executor, providers, stats, ids = _engine(memory_repo, "raccoon", None)

    class TransientProvider(_Provider):
        async def stream_chat(self, data, payload, model):
            if not self.calls:
                self.calls.append((data["uid"], dict(payload), model))
                raise UpstreamHTTPError(503, b"temporarily unavailable")
            async for event in super().stream_chat(data, payload, model):
                yield event

    providers["raccoon"] = TransientProvider()
    request = parse_chat_request({
        "model": "original", "stream": stream, "reasoning_effort": "high",
        "messages": [{"role": "user", "content": "test"}],
    })
    scope = {"username": "alice", "provider_binding": "raccoon", "credential_ids": tuple(ids)}
    if stream:
        result = b"".join([frame async for frame in executor.stream(request, **scope)])
        assert b"ok" in result
    else:
        result = await executor.complete(request, **scope)
        assert result["choices"][0]["message"]["content"] == "ok"
    assert len(providers["raccoon"].calls) == 2
    assert providers["generic"].calls == []
    assert [item[1]["reasoning_effort"] for item in providers["raccoon"].calls] == ["high", "high"]
    assert stats.events[-1]["ok"]


@pytest.fixture()
def repo(memory_repo):
    """These P0 request boundaries do not test disk permissions or file locking."""
    return memory_repo


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("edge", [False, True])
async def test_raccoon_isolation_is_terminal_and_scoped(memory_repo, stream, edge):
    from src.engine.half_open import HalfOpenGuard
    from src.provider.raccoon.client import EdgeBlocked, ModelServiceDenied

    failure = EdgeBlocked("edge") if edge else ModelServiceDenied({})
    executor, providers, stats, ids = _engine(memory_repo, "raccoon", failure)
    guard = HalfOpenGuard()
    if stream:
        executor._deps.half_open = guard
    request = parse_chat_request({
        "model": "deepseek-v4.1-flash-1214", "stream": stream,
        "messages": [{"role": "user", "content": "test"}],
    })
    args = dict(username="u", provider_binding="raccoon", credential_ids=tuple(ids))
    if stream:
        data = b"".join([part async for part in executor.stream(request, **args)])
        assert failure.error_code.encode() in data
    else:
        with pytest.raises(type(failure)):
            await executor.complete(request, **args)
    assert len(providers["raccoon"].calls) == 1
    assert len(stats.events) == 1 and stats.events[0]["error_type"] == failure.error_code
    cid = stats.events[0]["credential_id"]
    credentials, db = memory_repo
    rows = {r["id"]: r for r in credentials.list_all()}
    assert all(r["cooling_until"] is None for k, r in rows.items() if k != cid)
    assert rows[cid]["err_count"] == 0
    if edge:
        assert rows[cid]["raccoon_last_edge"] and rows[cid]["cooling_until"] is None
    else:
        assert rows[cid]["cooling_kind"] == "raccoon_200114"
        assert rows[cid]["raccoon_denials"] == 1
        credentials.purge_expired_account_cooldowns(now=rows[cid]["cooling_until"])
        candidate = next(c for c in credentials.candidates() if c.credential_id == cid)
        key = executor._half_open_key(candidate, resolve("m", "m"), int(time.time()))
        assert key == (cid, "")
        assert guard.acquire(key) and not guard.acquire(key)
        credentials.save_success(cid)
        recovered = next(c for c in credentials.candidates() if c.credential_id == cid)
        assert not recovered.raccoon_denials


def test_raccoon_denial_rounds_and_late_responses(memory_repo, monkeypatch):
    repo, db = memory_repo
    cid = repo.add(provider="raccoon", credential_data={"uid": "one"})
    now = 1_800_000_000
    monkeypatch.setattr("src.db.repo.time.time", lambda: now)
    repo.note_raccoon_denial("missing", None)
    for count, delay in enumerate([300, 600, 1200, 1800, 1800], 1):
        repo.note_raccoon_denial(cid, None)
        now += 1
        repo.note_raccoon_denial(cid, None)
        repo.save_success(cid)
        row = repo.list_all()[0]
        assert row["raccoon_denials"] == count and row["raccoon_last_ok"] == now
        assert row["cooling_until"] == now - 1 + delay
        now = row["cooling_until"]
    repo.note_raccoon_denial(cid, None)
    repo.note_raccoon_denial(cid, now + 3600)
    assert repo.list_all()[0]["cooling_until"] == now + 3600
    assert repo.list_all()[0]["raccoon_denials"] == 6
    now += 3601
    repo.save_success(cid)
    assert repo.list_all()[0]["raccoon_denials"] == 0
    db.connect().execute("UPDATE credentials SET cooling_until=?,cooling_kind='restricted',"
                         "err_count=2 WHERE id=?", (now + 7200, cid))
    repo.note_raccoon_denial(cid, None)
    row = repo.list_all()[0]
    assert row["cooling_until"] == now + 7200 and row["cooling_kind"] == "restricted"
    assert row["err_count"] == 2
