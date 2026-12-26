"""v0.1.74 Round 2 tests: SQLite write lock, Chinese context compression &
TokenCalibrationRepository, DSH search date & /v1/tools/fetch alias,
per-model idle timeout overrides, credit_expiring alert, and CodeBuddy Intl checkin."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from src.api.context import build_context_compressor, context_window_for
from src.api.tools import _with_dates
from src.api.tools import create_router as create_tools_router
from src.config import Settings
from src.db.conn import Database
from src.db.migrate import SCHEMA_VERSION, apply_schema
from src.db.repo import RuntimeSettingsRepository
from src.db.token_calibration import TokenCalibrationRepository
from src.engine.compress import compress_messages, estimate_tokens
from src.engine.idle_timeout import (
    format_model_idle_timeouts,
    parse_model_idle_timeouts,
    resolve_idle_timeout,
)
from src.engine.sticky_trim import StickyTrimmer
from src.provider.codebuddy.intl import CodeBuddyIntlProvider
from src.runtime_settings import InvalidSetting, load_runtime_settings
from src.tasks.alerting import evaluate_alerts


def test_database_transaction_write_lock_serializes_threads_and_reenters(tmp_path):
    db = Database(tmp_path / "lock.sqlite3", strict_permissions=False)
    apply_schema(db.connect())
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for step in range(5):
                with db.transaction() as conn:
                    with db.transaction() as inner:
                        inner.execute(
                            "INSERT INTO runtime_settings (key, value, updated_at) "
                            "VALUES (?, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (f"k_{idx}_{step}", str(step), step),
                        )
                    assert conn is inner
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    db.close()
    assert errors == []


def test_compress_chinese_weight_structured_omission_and_lingxi_ceiling():
    assert estimate_tokens("你好世界") == pytest.approx(4.0)
    big_json = '{"items": [' + ",".join(['"abcdefghij"'] * 1200) + "]}"
    big_code = "```python\n" + ("x = 1\n" * 2000) + "```"
    big_text = "a" * 12000
    msgs = [
        {"role": "user", "content": big_json},
        {"role": "assistant", "content": big_code},
        {"role": "user", "content": big_text},
    ]
    compressed = compress_messages(
        msgs, max_input_tokens=4000, reserve_for_output=500, min_keep_messages=4,
        estimate_scale=1.5,
    )
    assert "原始 JSON 内容共" in compressed[0]["content"]
    assert "原始 代码块 内容共" in compressed[1]["content"]
    assert "中间 4000 字符已省略" in compressed[2]["content"]

    trimmer = StickyTrimmer()
    outcome = trimmer.compress(
        "k", msgs, max_input_tokens=6000, reserve_for_output=500,
        min_keep_messages=4, estimate_scale=1.5,
    )
    assert outcome.trimmed is True

    cache = {"lingxi": {"m": SimpleNamespace(max_input_tokens=1_048_576)}}
    assert context_window_for(cache, {}, "lingxi", "m") == 100_000

    settings = SimpleNamespace(
        tool_output_compress_enabled=False,
        context_compress_enabled=True,
        context_compress_reserve_tokens=500,
        context_compress_min_keep_messages=4,
        context_compress_safety_ratio=0.95,
        context_compress_sticky_enabled=False,
        prefix_debug_enabled=False,
    )
    compressor = build_context_compressor(
        {"codearts": {"m": SimpleNamespace(max_input_tokens=6000)}},
        {},
        settings,
        calibration=lambda _p, _m: 1.5,
    )
    out = compressor("codearts", "m", {"messages": msgs})
    assert out["messages"] is not msgs


def test_token_calibration_repository_median_clamp_and_invalidate(memory_repo):
    _, db = memory_repo
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    repo = TokenCalibrationRepository(db, min_samples=3, now_fn=lambda: 100.0, time_fn=lambda: 1000)
    assert repo.factor("codearts", "glm-5") == 1.0
    with db.transaction() as conn:
        for i in range(3):
            conn.execute(
                "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
                "input_tokens, input_tokens_estimate) "
                "VALUES (?, ?, 'u', 'codearts', 'glm-5', 1, ?, ?)",
                (f"e{i}", 900 + i, 150, 100.0),
            )
    repo.invalidate("codearts")
    assert repo.factor("codearts", "glm-5") == pytest.approx(1.5)
    repo.invalidate()
    assert repo.factor("codearts", "glm-5") == pytest.approx(1.5)


def test_idle_timeout_parse_format_resolve_and_runtime_settings(memory_repo):
    _, db = memory_repo
    parsed = parse_model_idle_timeouts('{"GPT-6 | High": 600, "gpt-6": 400}', strict=True)
    assert parsed == {"gpt-6|high": 600.0, "gpt-6": 400.0}
    assert format_model_idle_timeouts(parsed) == '{"gpt-6": 400.0, "gpt-6|high": 600.0}'
    assert resolve_idle_timeout(parsed, "gpt-6@miora", "high", 300.0) == 600.0
    assert resolve_idle_timeout(parsed, "gpt-6", "low", 300.0) == 400.0
    assert resolve_idle_timeout(parsed, "other", None, 300.0) == 300.0

    assert parse_model_idle_timeouts("not-json") == {}
    assert parse_model_idle_timeouts("[]") == {}
    assert parse_model_idle_timeouts({"": 10, "a|b|c": 10, "ok": 0, "big": 9999, "good": 120}) == {
        "good": 120.0,
    }

    settings = Settings(_env_file=None, APP_SECRET="secret")
    runtime = load_runtime_settings(settings, RuntimeSettingsRepository(db))
    runtime.set_many({"model_idle_timeout_seconds": '{"gpt-6|high": 500}'})
    assert runtime.model_idle_timeout_overrides == {"gpt-6|high": 500.0}
    with pytest.raises(InvalidSetting):
        runtime.set_many({"model_idle_timeout_seconds": '{"gpt-6": 99999}'})


def test_credit_expiring_alert_rule_and_codebuddy_intl_checkin():
    alerts = evaluate_alerts(
        pool={"total": 1, "ready": 1, "cooling": 0, "paused": 0, "disabled": 0},
        pool_ready_min=1,
        failing_tasks=[],
        expiring=[],
        error_counts=(0, 0),
        error_rate_threshold=0.5,
        error_rate_min_requests=10,
        credit_expiries=[
            {
                "id": "cred_1",
                "provider": "codearts",
                "nickname": "主号",
                "quota_expiry_ladder": [(1500, 120.0), (1500, 30.0), (5000, 10.0), (900, 50.0)],
            },
        ],
        credit_expiry_window_seconds=1000,
        now=1000,
    )
    assert len(alerts) == 1
    assert alerts[0].rule == "credit_expiring"
    assert alerts[0].scope == "cred_1:1500"
    assert alerts[0].detail["remaining"] == 150.0
    assert alerts[0].pii == ("主号",)

    assert CodeBuddyIntlProvider.growth is None
    assert callable(CodeBuddyIntlProvider.checkin)
    assert callable(CodeBuddyIntlProvider.checkin_scope)
    assert callable(CodeBuddyIntlProvider.checkin_status)


async def test_tools_with_dates_and_fetch_alias_route():
    assert _with_dates({"results": [{"title": "a"}, {"title": "b", "date": "2026-12-23"}]}) == {
        "results": [
            {"title": "a", "date": None},
            {"title": "b", "date": "2026-12-23"},
        ],
    }

    services = SimpleNamespace(
        executor=SimpleNamespace(),
        providers={"codebuddy": SimpleNamespace(fetch_url=lambda *a, **kw: None)},
        credentials=SimpleNamespace(candidates=lambda: []),
        limits=None,
    )
    router = create_tools_router(services)
    paths = {getattr(route, "path", "") for route in router.routes}
    assert "/v1/fetch" in paths
    assert "/v1/tools/fetch" in paths
    app = FastAPI()
    app.include_router(router)


async def test_miora_caches_confirmed_settings_and_reapplies_effort_after_tier_change():
    from src.provider.miora.client import MioraClient, _Account

    calls: list[tuple[str, dict]] = []
    runtime_control: dict[str, str | None] = {"tier": None, "effort": None}

    class FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def call(self, method, params):
            return {}

        async def rpc_frames(self, method, params):
            yield {"method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "ok"},
            }}}
            yield {"id": 1, "result": {"stopReason": "end_turn"}}

    provider = MioraClient()

    async def fake_runtime(cred, account):
        account.runtime_id = "rt_1"
        return "https://rt.example", "tok"

    async def fake_session(cred, account):
        # This turn's session is created only after both runtime controls are ready.
        assert runtime_control["tier"] is not None
        assert runtime_control["effort"] is not None
        return "sess_1"

    async def fake_request(cred, method, url, body=None, **kwargs):
        stage = url.rsplit("/", 1)[-1]
        assert method == "POST" and stage in {"update-subagent-models", "update-effort"}
        calls.append((stage, dict(body or {})))
        if stage == "update-subagent-models":
            runtime_control["tier"] = body["tierKey"]
            runtime_control["effort"] = None
        else:
            runtime_control["effort"] = body["effort"]
        return {}

    async def fake_init(conn, session):
        return {}

    provider._runtime = fake_runtime  # type: ignore[method-assign]
    provider._session = fake_session  # type: ignore[method-assign]
    provider._request = fake_request  # type: ignore[method-assign]
    provider._connection = lambda *a, **kw: FakeConn()  # type: ignore[method-assign]
    provider._initialize = fake_init  # type: ignore[method-assign]

    account = _Account(runtime_id="rt_1")
    cred = SimpleNamespace(access_token="t", user_id="u1")

    prompt = [{"type": "text", "text": "hi"}]

    # Turn 1: confirm tier, then the requested effort, before creating the session.
    async for _ in provider._stream_session_once(
        cred, account, {"reasoning_effort": "medium"}, prompt, ("m1", "pro"),
    ):
        pass
    assert calls == [
        ("update-subagent-models", {"tierKey": "pro"}),
        ("update-effort", {"effort": "medium"}),
    ]
    assert runtime_control == {"tier": "pro", "effort": "medium"}

    # Turn 2: same tier & effort -> 0 REST calls
    calls.clear()
    async for _ in provider._stream_session_once(
        cred, account, {"reasoning_effort": "medium"}, prompt, ("m1", "pro"),
    ):
        pass
    assert calls == []

    # Turn 3: changing tier invalidates effort; reapply exactly the requested value.
    async for _ in provider._stream_session_once(
        cred, account, {"reasoning_effort": "medium"}, prompt, ("m1", "max"),
    ):
        pass
    assert calls == [
        ("update-subagent-models", {"tierKey": "max"}),
        ("update-effort", {"effort": "medium"}),
    ]
    assert runtime_control == {"tier": "max", "effort": "medium"}

    # Turn 4: only effort changes -> only update-effort
    calls.clear()
    async for _ in provider._stream_session_once(
        cred, account, {"reasoning_effort": "high"}, prompt, ("m1", "max"),
    ):
        pass
    assert calls == [("update-effort", {"effort": "high"})]
    assert runtime_control == {"tier": "max", "effort": "high"}

    # Turn 5: unchanged confirmed controls still skip all redundant REST writes.
    calls.clear()
    async for _ in provider._stream_session_once(
        cred, account, {"reasoning_effort": "high"}, prompt, ("m1", "max"),
    ):
        pass
    assert calls == []
    assert runtime_control == {"tier": "max", "effort": "high"}


async def test_v0174_edge_branches_for_100_coverage(memory_repo):
    import sqlite3

    from src.api.context import _calibrated_scale
    from src.engine.compress import _structured_kind
    from src.engine.executor import (
        Executor,
        ExecutorDeps,
        _payload_input_estimate,
        _StreamState,
        _TimedReader,
    )
    from src.provider.base import Event, EventKind
    from src.provider.raccoon.client import RaccoonProvider

    credentials, db = memory_repo

    # 1. _calibrated_scale exception + non-positive / NaN
    def boom(_p, _m):
        raise RuntimeError("db err")

    assert _calibrated_scale(boom, "codearts", "m") == 1.0
    assert _calibrated_scale(lambda _p, _m: 0.0, "codearts", "m") == 1.0
    assert _calibrated_scale(lambda _p, _m: float("nan"), "codearts", "m") == 1.0

    # 2. _with_dates skips non-dict items
    assert _with_dates({"results": ["bad", {"title": "ok"}]}) == {
        "results": [{"title": "ok", "date": None}],
    }

    # 3. CredentialRepository.expiry_ladders
    credentials.add(provider="codearts", credential_data={"token": "t"}, nickname="n1")
    ladders = credentials.expiry_ladders()
    assert len(ladders) == 1 and ladders[0]["nickname"] == "n1"

    # 4. TokenCalibrationRepository cache hit + sqlite3.Error fallback
    class BrokenDB:
        def connect(self):
            raise sqlite3.OperationalError("locked")

    broken_cal = TokenCalibrationRepository(BrokenDB())
    assert broken_cal.factor("codearts", "m") == 1.0
    cal = TokenCalibrationRepository(db, now_fn=lambda: 10.0)
    assert cal.factor("codearts", "m") == 1.0
    assert cal.factor("codearts", "m") == 1.0  # hits cache

    # 5. _structured_kind invalid JSON starting with '{'
    assert _structured_kind("{not valid json") is None

    # 6. idle_timeout edge cases
    assert parse_model_idle_timeouts({123: 10, "a": True, "b": "x"}) == {}
    with pytest.raises(ValueError):
        parse_model_idle_timeouts("{bad", strict=True)
    with pytest.raises(ValueError):
        parse_model_idle_timeouts("[]", strict=True)
    assert resolve_idle_timeout({}, "m", "h", 300.0) == 300.0
    assert resolve_idle_timeout({"m": 10.0}, "", None, 300.0) == 300.0

    # 7. _payload_input_estimate non-dict & empty messages
    assert _payload_input_estimate(None) is None
    assert _payload_input_estimate({"messages": []}) is None

    # 8. Executor._next_event with model_idle_timeout_overrides
    async def one_event():
        yield Event(kind=EventKind.CONTENT, content="hi")

    ex = Executor(ExecutorDeps(
        providers={},
        credentials=credentials,
        scheduler=SimpleNamespace(),
        stream_idle_timeout_seconds=10.0,
        model_idle_timeout_overrides={"m|high": 20.0},
    ))
    state = _StreamState(translator=SimpleNamespace(), started=0.0, username="u")
    reader = _TimedReader(one_event().__aiter__())
    ev = await ex._next_event(reader, state, emitted=True, model="m", effort="high")
    assert ev is not None and ev.content == "hi"

    # 9. RaccoonProvider.stream_chat yielding >=2 events (hits first_logged=True branch)
    class TwoEventClient:
        async def stream_chat(self, payload, model, token, device_id=""):
            yield Event(kind=EventKind.CONTENT, content="a")
            yield Event(kind=EventKind.CONTENT, content="b")

    r_prov = RaccoonProvider(client=TwoEventClient())
    got = [e async for e in r_prov.stream_chat({"access_token": "tok"}, {}, "m")]
    assert len(got) == 2

    # 10. evaluate_alerts credit_expiring skips empty ladder
    assert evaluate_alerts(
        pool={"total": 1, "ready": 1, "cooling": 0, "paused": 0, "disabled": 0},
        pool_ready_min=1,
        failing_tasks=[],
        expiring=[],
        error_counts=(0, 0),
        error_rate_threshold=0.5,
        error_rate_min_requests=10,
        credit_expiries=[{"id": "c1", "provider": "codearts", "quota_expiry_ladder": None}],
        credit_expiry_window_seconds=3600,
        now=1000,
    ) == []


