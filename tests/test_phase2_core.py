"""Phase 2 P1 核心引擎、流式协议、数据防污染与错误分类回归单测。"""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace

import pytest

from src.api.streaming import with_keepalive
from src.compat.openai.errors import UpstreamStreamError
from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.compat.openai.response import StreamTranslator, aggregate
from src.compat.responses.response import completion_to_response
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.executor import (
    Executor,
    ExecutorDeps,
    NoHealthyCredential,
    _endpoint_limited,
    _endpoint_limited_message,
    _error_type_for,
    _failure_type,
    _image_mimes,
)
from src.engine.scheduler import Candidate, Scheduler
from src.engine.sse import SSEFrame
from src.provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamHTTPError,
    sanitize_tool_patterns,
    strip_client_hint_fields,
)
from src.provider.openai_chunk import usage_from_openai
from src.provider.qoder.client import QoderClient
from src.stats.collector import (
    _UNCONTROLLED_ERROR_TYPE_WARNED,
    StatsCollector,
    _normalize_error_type,
)
from src.stats.query import StatsQuery
from src.webapp.access_log import _should_log
from tests.helpers.constants import SECRET


class _Scripted:
    def __init__(self, pid: str, outcomes: list, *, image_mime_whitelist=None) -> None:
        self.id = pid
        self._outcomes = list(outcomes)
        self.calls = 0
        self.last_payload = None
        if image_mime_whitelist is not None:
            self.image_mime_whitelist = image_mime_whitelist

    async def stream_chat(self, _cred, payload, _model):
        self.calls += 1
        self.last_payload = payload
        item = self._outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        for event in item:
            yield event


def _mem_repo():
    db = Database(":memory:")
    apply_schema(db.connect())
    return db, CredentialRepository(db, CredentialCipher(SECRET))


async def test_keepalive_emits_heartbeat_before_frame_when_both_ready(monkeypatch):
    """03bd5658: 心跳定时器与上游帧同时就绪时先发心跳再发帧，不吞心跳。"""
    async def frames():
        yield b"data: hi\n\n"

    real_wait = asyncio.wait

    async def both_done(tasks, **_kwargs):
        task_list = list(tasks)
        await asyncio.gather(*task_list, return_exceptions=True)
        return set(task_list), set()

    monkeypatch.setattr(asyncio, "wait", both_done)
    out = [chunk async for chunk in with_keepalive(frames(), interval=0.0,
                                                   keepalive_frame=b": ping\n\n")]
    monkeypatch.setattr(asyncio, "wait", real_wait)
    assert out[0] == b": ping\n\n"
    assert b"data: hi\n\n" in out


def test_upstream_stream_error_retry_at_uses_injectable_clock():
    """4c124bc3: 流内 retry_at 优先取事件 retry_at，否则用注入时钟，拒绝 bool/<=0。"""
    assert UpstreamStreamError(Event(kind=EventKind.ERROR, retry_at=2000)).retry_at == 2000
    assert UpstreamStreamError(
        Event(kind=EventKind.ERROR, retry_after_seconds=30), now=lambda: 1000).retry_at == 1030
    assert UpstreamStreamError(
        Event(kind=EventKind.ERROR, retry_after_seconds=True)).retry_at is None
    assert UpstreamStreamError(
        Event(kind=EventKind.ERROR, retry_after_seconds=0)).retry_at is None
    assert UpstreamStreamError(
        Event(kind=EventKind.ERROR, retry_after_seconds=10)).retry_at is not None

    qoder = QoderClient(now=lambda: 5000)
    import json
    frame = SSEFrame(event=None, data=json.dumps({
        "statusCodeValue": 403,
        "body": '{"isQueued":true,"retryAfterSeconds":12}',
    }))
    events = qoder._decode_frame(frame)
    assert len(events) == 1 and events[0].retry_at == 5012


def test_usage_from_openai_rejects_negative_and_non_finite():
    """aba8ba5f: 负数 token 与 NaN/Inf/负数 credit 一律按未上报（None）丢弃。"""
    u = usage_from_openai({
        "prompt_tokens": -5,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": -1},
        "completion_tokens_details": {"reasoning_tokens": 3},
        "credit": -2.5,
    }, credit=True)
    assert u.input_tokens is None and u.output_tokens == 10
    assert u.cached_tokens is None and u.reasoning_tokens == 3
    assert u.credit is None

    for bad in (float("nan"), float("inf"), float("-inf")):
        assert usage_from_openai({"credit": bad}, credit=True).credit is None
    assert usage_from_openai({"credit": 1.5}, credit=True).credit == 1.5


def test_responses_completion_to_response_excludes_bool_usage():
    """3875eba1: bool 是 int 子类，usage 计数必须排除 bool。"""
    resp = completion_to_response({
        "model": "glm-5.3",
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": True,
            "completion_tokens": False,
            "total_tokens": True,
            "prompt_tokens_details": {"cached_tokens": True},
            "completion_tokens_details": {"reasoning_tokens": False},
        },
    })
    assert resp["usage"]["input_tokens"] == 0
    assert resp["usage"]["output_tokens"] == 0
    assert resp["usage"]["total_tokens"] == 0
    assert resp["usage"]["input_tokens_details"]["cached_tokens"] == 0
    assert resp["usage"]["output_tokens_details"]["reasoning_tokens"] == 0


def test_openai_aggregate_backfills_tool_name_and_emits_logprobs_null():
    """a07b0eda + ac14ba27: 后到分片补齐工具名、不覆盖已有 name，并附 logprobs: None。"""
    events = [
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "", "arguments": '{"a":'},
        }]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
            "index": 0, "function": {"name": "get_weather", "arguments": "1}"},
        }]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
            "index": 0, "function": {"name": "other_name", "arguments": ""},
        }]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ]
    res = aggregate(events, "glm-5.3")
    choice = res["choices"][0]
    assert choice["logprobs"] is None
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert choice["message"]["tool_calls"][0]["function"]["arguments"] == '{"a":1}'

    tr = StreamTranslator("glm-5.3")
    chunk_bytes = b"".join(tr.translate(Event(kind=EventKind.CONTENT, content="hi")))
    assert b'"logprobs": null' in chunk_bytes


def test_sanitize_tool_patterns_and_strip_client_hints():
    """清洗非法 regex/NUL/非字符串 pattern，并剥离 store/prompt_cache_retention。"""
    # 无 tools / 全部合法 → 零拷贝返回原对象
    clean = {"messages": [], "tools": [
        "bad-tool",
        {"type": "function", "function": "bad-fn"},
        {"type": "function", "function": {"name": "ok", "parameters": "bad-params"}},
        {"type": "function", "function": {
            "name": "grep",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string", "pattern": "^[a-z]+$"}},
                "enum": [{"pattern": "["}],
                "anyOf": [{"type": "string"}],
                "dependentSchemas": [{"a": {"type": "string"}}],
            },
        }},
    ]}
    assert sanitize_tool_patterns(clean) is clean
    assert sanitize_tool_patterns({"messages": []}) == {"messages": []}

    # 含非法 pattern（非 str / NUL / 编不过 / properties 子 schema / list）
    dirty = {"tools": [{
        "type": "function",
        "function": {
            "name": "t1",
            "parameters": {
                "type": "object",
                "pattern": 123,
                "properties": {
                    "pattern": {"type": "string", "pattern": "a\x00b"},
                    "regex": {"type": "string", "pattern": "[unclosed"},
                },
                "anyOf": [{"pattern": "[bad"}],
                "dependentSchemas": [{"k": {"pattern": "[bad"}}, "scalar"],
            },
        },
    }]}
    out = sanitize_tool_patterns(dirty, channel="codebuddy")
    assert out is not dirty
    params = out["tools"][0]["function"]["parameters"]
    assert "pattern" not in params
    assert "pattern" in params["properties"]
    assert "pattern" not in params["properties"]["pattern"]
    assert "pattern" not in params["properties"]["regex"]
    assert "pattern" not in params["anyOf"][0]
    assert "pattern" not in params["dependentSchemas"][0]["k"]

    # strip_client_hint_fields
    plain = {"model": "m", "messages": []}
    assert strip_client_hint_fields(plain) is plain
    with_hints = {"model": "m", "store": True, "prompt_cache_retention": "24h"}
    stripped = strip_client_hint_fields(with_hints, channel="trae")
    assert stripped == {"model": "m"} and "store" in with_hints


def test_access_log_includes_v1beta():
    """37302497: Gemini /v1beta 纳入访问日志。"""
    assert _should_log("/v1beta/models/glm:generateContent") is True
    assert _should_log("/v1beta") is True


def test_scheduler_restricted_repeat_in_cooldown_does_not_escalate():
    """22ff4e37: 冷却期内的 RESTRICTED 重复命中不抬高 err_count，仅在 retry_at 更晚时延长。"""
    sched = Scheduler()
    now = 10_000
    cand = Candidate(credential_id="c1", provider="raccoon", cooling_until=now + 3600, err_count=1)
    same = sched.note_error(cand, ErrKind.RESTRICTED, now=now)
    assert same.err_count == 1 and same.cooling_until == now + 3600
    extended = sched.note_error(cand, ErrKind.RESTRICTED, now=now, retry_at=now + 7200)
    assert extended.err_count == 1 and extended.cooling_until == now + 7200


async def test_stream_truncated_emits_error_frame_and_abnormal_finish_records_failure():
    """bf7b9645 + 2d0e0aaf: 截断发 error 帧不伪造 stop；异常 finish_reason 记失败且零冷却。"""
    db, creds = _mem_repo()
    try:
        cid = creds.add(provider="codearts", credential_data={"ak": "1"})
        collector = StatsCollector(db)
        # 1) 截断流（无 FINISH）
        p1 = _Scripted("codearts", [[Event(kind=EventKind.CONTENT, content="partial")]])
        ex1 = Executor(ExecutorDeps(providers={"codearts": p1}, credentials=creds,
                                    scheduler=Scheduler(), default_model="glm-5.3",
                                    stats=collector))
        req = parse_chat_request({"model": "glm-5.3@codearts", "stream": True,
                                  "messages": [{"role": "user", "content": "hi"}]})
        frames = [f async for f in ex1.stream(req, username="alice")]
        assert any(b"truncated_stream" in f for f in frames)
        assert not any(b'"finish_reason": "stop"' in f for f in frames)

        # 2) 异常 finish_reason="network_error" → 记失败 upstream_error，凭证不冷却
        p2 = _Scripted("codearts", [[
            Event(kind=EventKind.CONTENT, content="half"),
            Event(kind=EventKind.FINISH, finish_reason="network_error"),
        ]])
        ex2 = Executor(ExecutorDeps(providers={"codearts": p2}, credentials=creds,
                                    scheduler=Scheduler(), default_model="glm-5.3",
                                    stats=collector))
        frames2 = [f async for f in ex2.stream(req, username="alice")]
        assert frames2
        rows = db.connect().execute(
            "SELECT ok, error_type FROM usage_events ORDER BY rowid").fetchall()
        assert [(r["ok"], r["error_type"]) for r in rows] == [
            (0, "truncated_stream"), (0, "upstream_error")]
        assert db.connect().execute(
            "SELECT cooling_until FROM credentials WHERE id = ?", (cid,)).fetchone()[0] is None
    finally:
        db.close()


async def test_endpoint_kind_and_image_mime_whitelist_and_whole_pool_burst():
    """a643cdbf + 3a3c96b2 + ad38e869: ENDPOINT 四路径、图片 MIME 拦截、全池才整批暂停。"""
    db, creds = _mem_repo()
    try:
        c1 = creds.add(provider="trae", credential_data={"t": "1"})
        c2 = creds.add(provider="trae", credential_data={"t": "2"})
        # 1) 流式 & 非流式 ENDPOINT（HTTP 与流内）
        ep_err = Event(kind=EventKind.ERROR, error_code=4011, error_message="rate limit",
                       error_kind=ErrKind.ENDPOINT)

        class _HttpEp(UpstreamHTTPError):
            def kind(self) -> ErrKind:
                return ErrKind.ENDPOINT

        for outcomes in ([[ep_err]], [_HttpEp(429, b"4011")]):
            p = _Scripted("trae", outcomes)
            ex = Executor(ExecutorDeps(providers={"trae": p}, credentials=creds,
                                       scheduler=Scheduler(), default_model="glm-5.3"))
            req_s = parse_chat_request({"model": "glm-5.3@trae", "stream": True,
                                        "messages": [{"role": "user", "content": "hi"}]})
            frames = [f async for f in ex.stream(req_s, username="alice")]
            assert b"upstream endpoint is rate limiting" in b"".join(frames)
            assert p.calls == 1  # 跳过整渠道，不打第二个号

            p_c = _Scripted("trae", list(outcomes))
            ex_c = Executor(ExecutorDeps(providers={"trae": p_c}, credentials=creds,
                                         scheduler=Scheduler(), default_model="glm-5.3"))
            req_c = parse_chat_request({"model": "glm-5.3@trae",
                                        "messages": [{"role": "user", "content": "hi"}]})
            with pytest.raises(NoHealthyCredential, match="upstream endpoint is rate limiting"):
                await ex_c.complete(req_c, username="alice")
            assert p_c.calls == 1

        # _endpoint_limited 防御分支 + _error_type_for / _failure_type
        assert _endpoint_limited(None) is False
        assert _endpoint_limited(RuntimeError("no kind")) is False
        assert ": " not in _endpoint_limited_message(None)
        assert _error_type_for(ErrKind.ENDPOINT) == "endpoint_rate_limited"
        assert _error_type_for(ErrKind.IMAGE_FORMAT) == "image_format"
        assert _error_type_for(ErrKind.UPSTREAM_SERVER) == "upstream_error"
        assert _failure_type(None, RuntimeError("disk full")) == "unclassified_error"

        # 2) 图片 MIME 白名单（流式与非流式，覆盖多图混合与畸形块）
        assert _image_mimes({"messages": "bad"}) == []
        assert _image_mimes({"messages": [
            "bad", {"content": "str"},
            {"content": ["bad", {"type": "text"}, {"type": "image_url", "image_url": "bad"},
                         {"type": "image_url", "image_url": {"url": "https://x/a.png"}},
                         {"type": "image_url", "image_url": {"url": "data:image/tiff;base64,AA"}}]},
        ]}) == ["image/tiff"]
        img_req_body = {
            "model": "glm-5.3@trae",
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
                {"type": "image_url", "image_url": {"url": "data:image/tiff;base64,AA"}},
            ]}],
        }
        p_img = _Scripted("trae", [], image_mime_whitelist=frozenset({"image/png"}))
        ex_img = Executor(ExecutorDeps(providers={"trae": p_img}, credentials=creds,
                                       scheduler=Scheduler(), default_model="glm-5.3"))
        frames_img = [f async for f in ex_img.stream(
            parse_chat_request({**img_req_body, "stream": True}), username="alice")]
        assert b"unsupported image format" in b"".join(frames_img)
        with pytest.raises(InvalidRequest, match="unsupported image format"):
            await ex_img.complete(parse_chat_request(img_req_body), username="alice")
        # 合法图片放行
        p_ok = _Scripted("trae", [[Event(kind=EventKind.CONTENT, content="ok"),
                                   Event(kind=EventKind.FINISH, finish_reason="stop")]],
                         image_mime_whitelist=frozenset({"image/png"}))
        ex_ok = Executor(ExecutorDeps(providers={"trae": p_ok}, credentials=creds,
                                      scheduler=Scheduler(), default_model="glm-5.3"))
        ok_body = {"model": "glm-5.3@trae", "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
        ]}]}
        assert (await ex_ok.complete(parse_chat_request(ok_body), username="alice"))["choices"]

        # 3) ad38e869: 3 号中 2 不升级，3/3 升级且 raccoon 仅停 1h；读池失败不升级
        r1 = creds.add(provider="raccoon", credential_data={"t": "1"})
        r2 = creds.add(provider="raccoon", credential_data={"t": "2"})
        r3 = creds.add(provider="raccoon", credential_data={"t": "3"})
        ex_b = Executor(ExecutorDeps(providers={}, credentials=creds,
                                     scheduler=Scheduler(), default_model="glm-5.3"))
        ex_b._pause_provider_on_burst("raccoon", r1)
        ex_b._pause_provider_on_burst("raccoon", r2)
        assert db.connect().execute(
            "SELECT cooling_until FROM credentials WHERE id = ?", (r3,)).fetchone()[0] is None
        ex_b._pause_provider_on_burst("raccoon", r3)
        assert db.connect().execute(
            "SELECT cooling_until FROM credentials WHERE id = ?", (r3,)).fetchone()[0] is not None

        def _boom_candidates(**_k):
            raise RuntimeError("db")

        bad_creds = SimpleNamespace(candidates=_boom_candidates)
        ex_err = Executor(ExecutorDeps(providers={}, credentials=bad_creds,
                                       scheduler=Scheduler(), default_model="glm-5.3"))
        ex_err._pause_provider_on_burst("trae", c1)
        ex_err._pause_provider_on_burst("trae", c2)  # 读池异常保守跳过，不抛错
    finally:
        db.close()


def test_stats_error_attribution_client_disconnect_content_rejected_and_warn(caplog):
    """排除 client_disconnect、content_rejected 不占分母、未知 error_type 告警。"""
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        collector = StatsCollector(db)
        query = StatsQuery(db)
        now = 1_700_000_000
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="client_disconnect", now=now)
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="upstream_blocked", now=now)
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="content_rejected", now=now)
        collector.record(username="u", provider="trae", model="m", ok=True, now=now)

        # 归因排行排除 client_disconnect，client_disconnect_count 单列统计
        errs = query.errors(now=now + 10)
        types = {row["error_type"] for row in errs}
        assert "client_disconnect" not in types
        assert {"upstream_blocked", "content_rejected"} <= types
        assert query.client_disconnect_count(now=now + 10) == 1
        assert query.client_disconnect_count(since=now - 10) == 1

        # content_rejected 不占 usage_hourly.requests 分母（4 条明细里 3 条计入 requests）
        assert query.overview()["requests"] == 3
        collector.rollup_hourly()
        assert query.overview()["requests"] == 3

        # 未知 error_type 仅首次告警并归一 None
        _UNCONTROLLED_ERROR_TYPE_WARNED.clear()
        with caplog.at_level("WARNING"):
            assert _normalize_error_type("typo_kind_xyz", provider="trae") is None
            assert _normalize_error_type("typo_kind_xyz", provider="trae") is None
        warns = [r for r in caplog.records if "typo_kind_xyz" in r.message]
        assert len(warns) == 1
        assert math.isfinite(1.0)
    finally:
        db.close()


@pytest.mark.parametrize("admitted", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_local_image_rejection_is_controlled_before_any_account_gates(admitted, stream):
    from src.engine.half_open import HalfOpenGuard
    from src.engine.inflight import InflightGuard
    from tests.engine.test_account_admission import _Accounts

    db, credentials = _mem_repo()
    try:
        pid = "raccoon" if admitted else "trae"
        cid = credentials.add(provider=pid, credential_data={"uid": "local-account"})
        db.connect().execute("UPDATE credentials SET cooling_until=1 WHERE id=?", (cid,))
        provider = (_Accounts(pid) if admitted else
                    _Scripted(pid, [], image_mime_whitelist=frozenset({"image/png"})))
        provider.image_mime_whitelist = frozenset({"image/png"})
        inflight = InflightGuard(lambda: 1)
        probe = HalfOpenGuard()
        executor = Executor(ExecutorDeps(
            providers={pid: provider}, credentials=credentials, scheduler=Scheduler(),
            default_model="glm-5.3", inflight=inflight, half_open=probe,
            stats=StatsCollector(db)))
        req = parse_chat_request({
            "model": "glm-5.3@" + pid,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/tiff;base64,AA"}},
            ]}],
            "stream": stream,
        })
        if stream:
            terminals = []
            frames = [frame async for frame in executor.stream(
                req, on_terminal=lambda code, message: terminals.append((code, message)))]
            assert b"unsupported image format" in b"".join(frames)
            assert len(terminals) == 1 and terminals[0][0] == "invalid_request"
        else:
            with pytest.raises(InvalidRequest, match="unsupported image format"):
                await executor.complete(req)
        assert inflight.total() == 0 and not probe.acquired((cid, ""))
        assert executor._pending_probe == {}
        # Pure local validation is not an upstream attempt or another usage charge.
        assert db.connect().execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0
        row = db.connect().execute(
            "SELECT cooling_until,disabled FROM credentials WHERE id=?", (cid,)).fetchone()
        assert row[:] == (1, 0)
        if admitted:
            assert provider.admit_calls == 0 and not provider.admissions and not provider.calls
        else:
            assert provider.calls == 0
    finally:
        db.close()


@pytest.mark.parametrize("hook,expected", [(None, True), (True, True), (False, False)])
def test_executor_checks_optional_provider_local_admission_capability(hook, expected):
    db, credentials = _mem_repo()
    try:
        provider = SimpleNamespace(readiness_for=lambda *_args: None,
                                   try_admit=lambda *_args: None,
                                   stream_chat_admitted=lambda *_args: None)
        if hook is not None:
            provider.supports_local_admission = lambda: hook
        executor = Executor(ExecutorDeps(providers={"raccoon": provider},
                                         credentials=credentials, scheduler=Scheduler()))
        assert executor._supports_admission("raccoon") is expected
    finally:
        db.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_legacy_provider_gate_capability_keeps_original_stream_path(stream):
    db, credentials = _mem_repo()
    try:
        credentials.add(provider="raccoon", credential_data={"uid": "local-account"})
        provider = _Scripted("raccoon", [[Event(kind=EventKind.CONTENT, content="legacy"),
                                         Event(kind=EventKind.FINISH, finish_reason="stop")]])
        def forbidden(*_args, **_kwargs):
            raise AssertionError("legacy gates must not be bypassed through new admission")
        provider.readiness_for = forbidden
        provider.try_admit = forbidden
        provider.stream_chat_admitted = forbidden
        provider.supports_local_admission = lambda: False
        executor = Executor(ExecutorDeps(providers={"raccoon": provider},
                                         credentials=credentials, scheduler=Scheduler()))
        req = parse_chat_request({"model": "glm-5.3@raccoon", "stream": stream,
                                  "messages": [{"role": "user", "content": "hi"}]})
        if stream:
            result = b"".join([frame async for frame in executor.stream(req)])
            assert b"legacy" in result
        else:
            result = await executor.complete(req)
            assert result["choices"][0]["message"]["content"] == "legacy"
        assert provider.calls == 1
    finally:
        db.close()


def test_legacy_lease_helpers_keep_inflight_and_probe_release_symmetric():
    from src.engine.half_open import HalfOpenGuard
    from src.engine.inflight import InflightGuard

    db, credentials = _mem_repo()
    try:
        cid = credentials.add(provider="trae", credential_data={"uid": "local-account"})
        inflight = InflightGuard(lambda: 3)
        probe = HalfOpenGuard()
        executor = Executor(ExecutorDeps(providers={}, credentials=credentials,
                                         scheduler=Scheduler(), inflight=inflight, half_open=probe))
        account_key, model_key = (cid, ""), (cid, "glm-5.3")
        with executor._request_scope("glm-5.3"):
            for key in (account_key, model_key):
                assert probe.acquire(key)
                executor._pending_probe[cid] = key
                executor._lease(cid)
            assert inflight.count(cid) == 2
            executor._release(cid)
            assert inflight.count(cid) == 1 and executor._probe_leases[cid] == [account_key]
            executor._confirm_probe(cid)
            assert probe.recovered(account_key)
            executor._release(cid)
        executor._confirm_probe(cid)  # Empty legacy stack is a no-op, not another request's probe.
        executor._confirm_probe(None)
        executor._release(cid)
        assert inflight.total() == 0 and executor._probe_leases == {}
    finally:
        db.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_pre_admission_content_refusal_never_falls_back_to_another_model(stream):
    from src.engine.executor import ContentRejected
    from src.engine.inflight import InflightGuard
    from tests.engine.test_account_admission import _Accounts

    db, credentials = _mem_repo()
    try:
        cid = credentials.add(provider="raccoon", credential_data={"uid": "local-account"})
        credentials.add(provider="trae", credential_data={"uid": "fallback-account"})
        primary = _Accounts("raccoon")
        fallback = _Scripted("trae", [[Event(kind=EventKind.CONTENT, content="fallback"),
                                       Event(kind=EventKind.FINISH, finish_reason="stop")]])
        def rejected(_payload):
            raise ContentRejected("local content gate refused the request")
        primary.validate_admission_payload = rejected
        inflight = InflightGuard(lambda: 1)
        executor = Executor(ExecutorDeps(
            providers={"raccoon": primary, "trae": fallback}, credentials=credentials,
            scheduler=Scheduler(), inflight=inflight,
            model_aliases={"raccoon": {"primary": "primary"},
                           "trae": {"secondary": "secondary"}},
            fallback_groups={"fast": ["primary", "secondary"]}))
        request = parse_chat_request({"model": "primary", "stream": stream,
                                      "messages": [{"role": "user", "content": "hi"}]})
        if stream:
            result = b"".join([frame async for frame in executor.stream(request)])
            assert b"local content gate refused" in result and b"fallback" not in result
        else:
            with pytest.raises(ContentRejected, match="local content gate refused"):
                await executor.complete(request)
        assert primary.admit_calls == 0 and not primary.admissions and not primary.calls
        assert fallback.calls == 0 and inflight.total() == 0
        row = db.connect().execute(
            "SELECT disabled,cooling_until FROM credentials WHERE id=?", (cid,)).fetchone()
        assert row[:] == (0, None)
    finally:
        db.close()
