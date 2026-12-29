from __future__ import annotations

import time

import pytest

from src.compat.openai.request import parse_chat_request
from src.config import Settings
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import RuntimeSettingsRepository
from src.engine.executor import Executor, ExecutorDeps
from src.engine.model_resolver import resolve
from src.engine.scheduler import Scheduler
from src.provider.base import Event, EventKind, Quota, UpstreamIncompleteResponse, Usage
from src.runtime_settings import RuntimeSettings

MODEL = "deepseek-v4.1-flash-1214@miora"


class _Stats:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def record(self, **fields) -> None:
        self.events.append(fields)


class _Provider:
    def __init__(self, actions: list[str], *, probe_remaining: float | None = None) -> None:
        self.actions = actions
        self.probe_remaining = probe_remaining
        self.calls: list[str] = []
        self.probes = 0

    async def probe_quota(self, data: dict) -> Quota:
        self.probes += 1
        return Quota(remaining=self.probe_remaining, total=100,
                     probed_at=int(time.time()), zero_evidence=self.probe_remaining == 0)

    async def stream_chat(self, data: dict, payload: dict, model: str):
        self.calls.append(data["uid"])
        action = self.actions[min(len(self.calls) - 1, len(self.actions) - 1)]
        if action == "success":
            yield Event(kind=EventKind.CONTENT, content="ok")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")
            return
        if action == "content_refusal":
            yield Event(kind=EventKind.CONTENT, content="visible")
        elif action == "usage_refusal":
            yield Event(kind=EventKind.USAGE, usage=Usage(input_tokens=7, output_tokens=0))
        raise UpstreamIncompleteResponse(
            "private refusal", stop_reason="refusal",
            retryable_before_output=action != "nonretry_refusal",
            may_be_credit_exhausted=action == "credit_refusal")


def _make_executor(memory_repo, *, miora_actions: list[str], miora_count: int = 1,
                   enabled=False, probe_remaining: float | None = None):
    credentials, _db = memory_repo
    miora = _Provider(miora_actions, probe_remaining=probe_remaining)
    generic = _Provider(["success"])
    ids = [credentials.add(provider="miora", credential_data={"uid": str(index)})
           for index in range(miora_count)]
    generic_id = credentials.add(provider="generic", credential_data={"uid": "generic"})
    for credential_id in ids + [generic_id]:
        credentials.save_quota(
            credential_id, Quota(remaining=100, total=100, probed_at=int(time.time())))
    stats = _Stats()
    executor = Executor(ExecutorDeps(
        providers={"miora": miora, "generic": generic},
        credentials=credentials,
        scheduler=Scheduler(),
        stats=stats,
        miora_refusal_retry_enabled=enabled,
    ))
    return executor, credentials, miora, generic, stats, ids


def _request(stream: bool):
    return parse_chat_request({
        "model": MODEL,
        "stream": stream,
        "messages": [{"role": "user", "content": "hello"}],
    })


def _rows(credentials) -> dict[str, dict]:
    return {row["id"]: row for row in credentials.list_all()}


def _assert_refusal_event(stats: _Stats) -> None:
    refusal_events = [event for event in stats.events
                      if event.get("error_type") == "upstream_refusal"]
    assert len(refusal_events) == 1


def test_miora_refusal_retry_setting_default_and_explicit() -> None:
    default = Settings(_env_file=None, app_secret="test-secret")
    explicit = Settings(_env_file=None, app_secret="test-secret",
                        miora_refusal_retry_enabled=True)
    assert default.miora_refusal_retry_enabled is False
    assert explicit.miora_refusal_retry_enabled is True


def test_runtime_property_and_hot_setting_round_trip() -> None:
    settings = Settings(_env_file=None, app_secret="test-secret")
    db = Database(":memory:")
    try:
        apply_schema(db.connect())
        runtime = RuntimeSettings(settings, RuntimeSettingsRepository(db))
        assert runtime.miora_refusal_retry_enabled is False
        assert isinstance(runtime.sticky_busy_spillover_enabled, bool)
        runtime.set("miora_refusal_retry_enabled", True)
        assert runtime.miora_refusal_retry_enabled is True
        runtime.set("miora_refusal_retry_enabled", None)
        assert runtime.miora_refusal_retry_enabled is False
    finally:
        db.close()


@pytest.mark.parametrize("enabled", [False, lambda: False])
@pytest.mark.parametrize("stream", [False, True])
async def test_disabled_refusal_recovery_does_not_retry(memory_repo, enabled, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal"], miora_count=2, enabled=enabled)
    request = _request(stream)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            request, username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(request, username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    rows = _rows(credentials)
    assert all(rows[credential_id]["err_count"] == 0
               and rows[credential_id]["cooling_until"] is None for credential_id in ids)


@pytest.mark.parametrize("enabled", [True, lambda: True])
@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_switches_to_healthy_miora_credential(
    memory_repo, enabled, stream,
):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal", "success"],
        miora_count=2, enabled=enabled)
    request = _request(stream)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            request, username="alice")])
        assert b"ok" in result
    else:
        result = await executor.complete(request, username="alice")
        assert result["choices"][0]["message"]["content"] == "ok"
    assert len(miora.calls) == 2
    assert miora.calls[0] != miora.calls[1]
    assert generic.calls == []
    assert not [event for event in stats.events
                if event.get("error_type") == "upstream_refusal"]
    rows = _rows(credentials)
    assert all(rows[credential_id]["err_count"] == 0
               and rows[credential_id]["cooling_until"] is None for credential_id in ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_restarts_same_miora_when_it_is_the_only_candidate(
    memory_repo, stream,
):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal", "success"],
        miora_count=1, enabled=True)
    request = _request(stream)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            request, username="alice")])
        assert b"ok" in result
    else:
        assert (await executor.complete(request, username="alice"))["choices"]
    assert miora.calls == ["0", "0"]
    assert generic.calls == []
    assert not [event for event in stats.events
                if event.get("error_type") == "upstream_refusal"]
    row = _rows(credentials)[ids[0]]
    assert row["err_count"] == 0 and row["cooling_until"] is None


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_is_strictly_one_retry_and_fail_closed(memory_repo, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal", "usage_refusal"],
        miora_count=2, enabled=True)
    request = _request(stream)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            request, username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(request, username="alice")
    assert len(miora.calls) == 2
    assert generic.calls == []
    _assert_refusal_event(stats)
    rows = _rows(credentials)
    assert all(rows[credential_id]["err_count"] == 0
               and rows[credential_id]["cooling_until"] is None for credential_id in ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_quota_exhaustion_precedes_refusal_recovery(memory_repo, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["credit_refusal", "success"],
        miora_count=2, enabled=True, probe_remaining=0)
    request = _request(stream)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            request, username="alice")])
        assert b"ok" in result
    else:
        assert (await executor.complete(request, username="alice"))["choices"]
    assert len(miora.calls) == 2
    assert miora.probes == 1
    assert generic.calls == []
    first = _rows(credentials)[ids[int(miora.calls[0])]]
    assert first["cooling_kind"] == "credit"
    assert first["cooling_until"] is not None
    assert not [event for event in stats.events
                if event.get("error_type") == "upstream_refusal"]


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_elapsed_limit_disables_retry(memory_repo, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal"], miora_count=2, enabled=True)
    executor._clock = lambda: time.monotonic() + 45.0
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            _request(stream), username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(_request(stream), username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    assert all(_rows(credentials)[credential_id]["cooling_until"] is None
               for credential_id in ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_requires_zero_visible_output(memory_repo, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["content_refusal"], miora_count=2, enabled=True)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            _request(stream), username="alice")])
        assert b"visible" in result and b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(_request(stream), username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    assert all(_rows(credentials)[credential_id]["cooling_until"] is None
               for credential_id in ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_recovery_requires_retryable_before_output(memory_repo, stream):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["nonretry_refusal"], miora_count=2, enabled=True)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            _request(stream), username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(_request(stream), username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    assert all(_rows(credentials)[credential_id]["cooling_until"] is None
               for credential_id in ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_target_none_preserves_usage_and_reports_refusal(
    memory_repo, monkeypatch, stream,
):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal"], miora_count=1, enabled=True)
    original = credentials.credential_data(ids[0])
    calls = 0

    def safe_data(credential_id: str):
        nonlocal calls
        calls += 1
        return original if calls == 1 else None

    monkeypatch.setattr(executor, "_safe_credential_data", safe_data)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            _request(stream), username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(_request(stream), username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    assert stats.events[0]["input_tokens"] == 7
    assert stats.events[0]["output_tokens"] == 0
    assert _rows(credentials)[ids[0]]["cooling_until"] is None


@pytest.mark.parametrize("stream", [False, True])
async def test_pinned_refusal_retry_preparation_failure_is_upstream_refusal(
    memory_repo, monkeypatch, stream,
):
    executor, credentials, miora, generic, stats, ids = _make_executor(
        memory_repo, miora_actions=["usage_refusal"], miora_count=1, enabled=True)
    original_prepare = executor._prepare_execution

    async def fail_pinned(*args, **kwargs):
        if kwargs.get("pinned") is not None:
            return None
        return await original_prepare(*args, **kwargs)

    monkeypatch.setattr(executor, "_prepare_execution", fail_pinned)
    if stream:
        result = b"".join([frame async for frame in executor.stream(
            _request(stream), username="alice")])
        assert b"upstream_refusal" in result
    else:
        with pytest.raises(UpstreamIncompleteResponse):
            await executor.complete(_request(stream), username="alice")
    assert len(miora.calls) == 1
    assert generic.calls == []
    _assert_refusal_event(stats)
    assert _rows(credentials)[ids[0]]["cooling_until"] is None


def test_pick_miora_refusal_retry_target_boundary_cases(memory_repo, monkeypatch):
    executor, credentials, _miora, _generic, _stats, ids = _make_executor(
        memory_repo, miora_actions=["success"], miora_count=1)
    generic_id = next(row["id"] for row in credentials.list_all()
                      if row["provider"] == "generic")
    target = resolve("deepseek-v4.1-flash-1214", "deepseek-v4.1-flash-1214")
    assert executor._pick_miora_refusal_retry_target(
        "missing", target, set()) is None
    assert executor._pick_miora_refusal_retry_target(
        generic_id, target, set()) is None
    with executor._request_scope(target.model):
        assert executor._pick_miora_refusal_retry_target(ids[0], target, {ids[0]}) == (
            ids[0], {"uid": "0"}, "same_credential_new_session")

    second = credentials.add(provider="generic", credential_data={"uid": "other"})
    with executor._request_scope(target.model):
        result = executor._pick_miora_refusal_retry_target(ids[0], target, {ids[0]})
    assert result == (ids[0], {"uid": "0"}, "same_credential_new_session")
    assert second != ids[0]

    monkeypatch.setattr(executor, "_safe_credential_data", lambda _cid: None)
    assert executor._pick_miora_refusal_retry_target(ids[0], target, set()) is None


def test_pick_miora_refusal_retry_target_skips_non_miora_and_undecryptable(
    memory_repo, monkeypatch,
):
    executor, credentials, _miora, _generic, _stats, ids = _make_executor(
        memory_repo, miora_actions=["success"], miora_count=1)
    other = credentials.add(provider="generic", credential_data={"uid": "other"})
    miora_second = credentials.add(provider="miora", credential_data={"uid": "1"})
    target = resolve("deepseek-v4.1-flash-1214", "deepseek-v4.1-flash-1214")
    original = executor._safe_credential_data

    def skip_one(credential_id: str):
        if credential_id == miora_second:
            return None
        return original(credential_id)

    monkeypatch.setattr(executor, "_safe_credential_data", skip_one)
    result = executor._pick_miora_refusal_retry_target(ids[0], target, {ids[0]})
    assert result == (ids[0], {"uid": "0"}, "same_credential_new_session")
    assert other != ids[0]


def test_main_wires_refusal_flag_into_executor_deps(monkeypatch, tmp_path):
    import src.main as main

    captured = []
    miora_kwargs = []
    real_deps = main.ExecutorDeps

    def capture_deps(**kwargs):
        captured.append(kwargs)
        return real_deps(**kwargs)

    real_database = main.Database

    class MemoryDatabase:
        def __init__(self, _path):
            self._database = real_database(":memory:")

        @property
        def path(self):
            return self._database.path

        def __getattr__(self, name):
            return getattr(self._database, name)

    class FakeMioraProvider:
        def __new__(cls, **kwargs):
            miora_kwargs.append(kwargs)
            return object()

    monkeypatch.setattr(main, "require_supported_platform", lambda: None)
    monkeypatch.setattr(main, "configure_logging", lambda _level: None)
    monkeypatch.setattr(main, "sync_root_handler", lambda _buffer: None)
    monkeypatch.setattr(main, "Database", MemoryDatabase)
    monkeypatch.setattr(main, "ReadOnlyPool", lambda _path: object())
    monkeypatch.setattr(main, "MioraProvider", FakeMioraProvider)
    monkeypatch.setattr(main, "ExecutorDeps", capture_deps)
    settings = Settings(_env_file=None, app_secret="test-secret-for-main", data_dir=str(tmp_path),
                        miora_refusal_retry_enabled=True)
    main.build_app(settings, users={})
    assert len(captured) == 1
    assert captured[0]["miora_refusal_retry_enabled"]() is True
    assert len(miora_kwargs) == 1
    assert "miora_refusal_retry_enabled" not in miora_kwargs[0]
