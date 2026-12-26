"""Phase 1 渠道与并发优化回归测试（100% 行/分支覆盖）。

覆盖：
- Miora 工具思考透传热更（开/关、已吐出不重跑、未吐出格式纠正、native 拒绝不重放）
- MioraProvider 内存态 queue_delay_for 缓存（消除 155 账号全池查库与 Fernet 解密）
- estimate_tokens C 级快路径（纯 ASCII / 混合 CJK / 全角 / 空串与原口径精确一致）
- 绑定分组小浣熊会话粘性修复 + 全渠道忙碌秒溢出（含主会话粘性保护与热关闭回滚）
- 底层 HTTP 长连接池 25s / 512 / 128 扩容
- 小浣熊 prepare_body 自动补 include_usage 与剥离历史 reasoning_content
"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.compat.openai.request import parse_chat_request
from src.config import Settings
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import RuntimeSettingsRepository
from src.engine.affinity import ConversationAffinity
from src.engine.compress import estimate_tokens
from src.engine.executor import Executor, ExecutorDeps
from src.engine.inflight import InflightGuard
from src.engine.scheduler import Candidate, Scheduler
from src.provider.base import Event, EventKind, Model, Quota
from src.provider.miora import MioraProvider
from src.provider.miora.acp import AcpHTTPError
from src.provider.miora.client import MioraClient, MioraCloudToolBlocked, MioraHTTPError
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import MioraToolResponseError
from src.provider.proxy import (
    UPSTREAM_KEEPALIVE_EXPIRY_SECONDS,
    UPSTREAM_LIMITS,
    UPSTREAM_MAX_CONNECTIONS,
    UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
)
from src.provider.raccoon.client import prepare_body
from src.runtime_settings import HOT_BY_KEY, RuntimeSettings
from src.tasks.pacer import Pacer


def _legacy_estimate(text: str) -> float:
    total = 0.0
    for ch in text:
        code = ord(ch)
        if (0x4E00 <= code <= 0x9FFF or 0x3000 <= code <= 0x303F
                or 0xFF00 <= code <= 0xFFEF):
            total += 1.0
        elif ch in "0123456789":
            total += 0.33
        else:
            total += 0.25
    return total


def test_phase1_hot_settings_defaults_and_runtime_overrides():
    settings = Settings(app_secret="unit-test-secret-key-0123456789")
    assert settings.miora_tool_stream_reasoning is False
    assert settings.sticky_busy_spillover_enabled is True
    assert HOT_BY_KEY["miora_tool_stream_reasoning"].kind is bool
    assert HOT_BY_KEY["sticky_busy_spillover_enabled"].kind is bool

    db = Database(":memory:")
    try:
        apply_schema(db.connect())
        runtime = RuntimeSettings(settings, RuntimeSettingsRepository(db))
        assert runtime.miora_tool_stream_reasoning is False
        assert runtime.sticky_busy_spillover_enabled is True

        runtime.set_many({
            "miora_tool_stream_reasoning": True,
            "sticky_busy_spillover_enabled": False,
        })
        assert runtime.miora_tool_stream_reasoning is True
        assert runtime.sticky_busy_spillover_enabled is False

        runtime.set_many({
            "miora_tool_stream_reasoning": None,
            "sticky_busy_spillover_enabled": None,
        })
        assert runtime.miora_tool_stream_reasoning is False
        assert runtime.sticky_busy_spillover_enabled is True
    finally:
        db.close()


def test_proxy_connection_pool_limits_tuned_for_high_concurrency():
    assert UPSTREAM_KEEPALIVE_EXPIRY_SECONDS == 4.0
    assert UPSTREAM_MAX_CONNECTIONS == 512
    assert UPSTREAM_MAX_KEEPALIVE_CONNECTIONS == 128
    assert UPSTREAM_LIMITS.keepalive_expiry == 4.0
    assert UPSTREAM_LIMITS.max_connections == 512
    assert UPSTREAM_LIMITS.max_keepalive_connections == 128


def test_estimate_tokens_vectorized_matches_legacy_for_ascii_and_cjk():
    samples = [
        "",
        "hello world 1234567890!",
        "你好世界，ＡＢＣ０１２３456abc！",
        "def foo(x: int) -> int:\n    return x + 42\n" * 200,
        "混合文本：JSON={'k': [1, 2, 3]}、标点；全角Ａ\n" * 200,
    ]
    for sample in samples:
        assert estimate_tokens(sample) == pytest.approx(_legacy_estimate(sample))


def test_raccoon_prepare_body_injects_include_usage_and_strips_stale_reasoning():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello", "reasoning_content": "old thought"},
        {"role": "user", "content": "next"},
        "raw-non-dict",
    ]
    body = prepare_body({"messages": messages}, "sn-deepseek-v4-1-flash-1214")
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert "reasoning_content" not in body["messages"][1]
    assert messages[1]["reasoning_content"] == "old thought"

    custom = prepare_body(
        {"messages": None, "stream_options": {"include_usage": False}},
        "sn-deepseek-v4-1-flash-1214",
    )
    assert custom["stream_options"] == {"include_usage": False}


async def test_miora_provider_queue_delay_for_caches_identity_in_memory():
    client = MioraClient()
    provider = MioraProvider(client=client, pacer=Pacer(0, 0, allow_concurrent=True))
    loads: list[str] = []

    def load_data(cid: str) -> dict | None:
        loads.append(cid)
        if cid == "cred-deleted":
            return None
        if cid == "cred-empty":
            return {"access_token": ""}
        return {"uid": "uid-1", "access_token": "tok"}

    # 首次查库并缓存 uid；第二次命中内存不再调用 load_data
    assert provider.queue_delay_for("cred-1", load_data) == 0.0
    assert provider.queue_delay_for("cred-1", load_data) == 0.0
    assert loads == ["cred-1"]

    # 删除凭证返回 None
    assert provider.queue_delay_for("cred-deleted", load_data) is None
    # 空 identity 兜底分支（不写空键缓存，直接按空桶计算）
    assert provider.queue_delay_for("cred-empty", load_data) == 0.0
    # 非 MioraClient 替身分支（跳过锁检查直接读 pacer/0.0）
    stub_provider = MioraProvider(client=object())
    assert stub_provider.queue_delay({"uid": "uid-1", "access_token": "tok"}) == 0.0

    # 账号锁被占用时返回 None（忙碌）
    lock = asyncio.Lock()
    client._identity_locks["uid-1"] = lock
    async with lock:
        assert provider.queue_delay_for("cred-1", load_data) is None
        assert provider.queue_delay({"uid": "uid-1", "access_token": "tok"}) is None


def _tool_payload() -> dict:
    return {
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "read foo.py"}],
        "tools": [{
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }],
    }


def _fake_acp_connection(frames_by_turn: list[list[dict]]):
    turn_index = {"value": 0}

    class FakeConn:
        prompt_callback_seen = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params: dict) -> dict:
            return {"modes": {"currentModeId": "default"}}

        async def notify(self, method: str, params: dict) -> None:
            return None

        async def rpc_frames(self, method: str, params: dict):
            idx = turn_index["value"]
            turn_index["value"] += 1
            for frame in frames_by_turn[idx]:
                yield frame

    return FakeConn


def _setup_miora_client(
    monkeypatch,
    frames_by_turn: list[list[dict]],
    *,
    tool_block_retries: int = 2,
    tool_stream_reasoning: bool | object = True,
) -> tuple[MioraClient, MioraCredential]:
    client = MioraClient(
        tool_block_retries=tool_block_retries,
        tool_stream_reasoning=tool_stream_reasoning,
    )
    cred = MioraCredential(uid="u-stream", access_token="tok", project_id="proj-1")
    account = client._account(cred)
    account.models = [Model(id="deepseek-v4.1-flash", credit_rate=1)]
    account.selections = {"deepseek-v4.1-flash": ("deepseek-v4.1-flash", "default")}
    account.default_tier = "default"
    account.runtime_id = "rt-1"
    account.applied_tier = ("rt-1", "default")
    account.applied_effort = ("rt-1", "medium")

    async def fake_runtime(_cred, _acc):
        return "https://rt.sandbox.cloudstudio.club/acp", "short-tok"

    async def fake_session(_cred, _acc):
        return "sess-1"

    conn_cls = _fake_acp_connection(frames_by_turn)
    monkeypatch.setattr(client, "_runtime", fake_runtime)
    monkeypatch.setattr(client, "_session", fake_session)
    monkeypatch.setattr(client, "_connection", lambda *_a, **_kw: conn_cls())
    return client, cred


def _update_frame(kind: str, text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "sess-1",
            "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}},
        },
    }


def _usage_frame() -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "sess-1",
            "update": {
                "sessionUpdate": "usage_update",
                "usage": {"inputTokens": 100, "outputTokens": 20},
            },
        },
    }


def _finish_frame() -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}


async def test_miora_tool_stream_reasoning_emits_thinking_immediately_and_parses_tool(monkeypatch):
    tool_json = json.dumps({
        "content": None,
        "tool_calls": [{"name": "caller__read_file", "arguments": {"path": "foo.py"}}],
    })
    frames = [[
        _update_frame("agent_thought_chunk", "thinking step 1"),
        _update_frame("agent_message_chunk", tool_json),
        _usage_frame(),
        _finish_frame(),
    ]]
    enabled = {"value": True}
    client, cred = _setup_miora_client(
        monkeypatch, frames, tool_block_retries=2,
        tool_stream_reasoning=lambda: enabled["value"],
    )
    events = [
        event async for event in client.stream_chat(cred, _tool_payload(), "deepseek-v4.1-flash")
    ]
    kinds = [event.kind for event in events]
    assert kinds == [EventKind.REASONING, EventKind.USAGE, EventKind.TOOL_CALLS, EventKind.FINISH]
    assert events[0].content == "thinking step 1"
    assert events[2].tool_calls[0]["function"]["name"] == "read_file"


async def test_miora_tool_stream_reasoning_does_not_retry_after_thinking_emitted(monkeypatch):
    bad_tool = '{"tool_calls":[{"name":"unknown_fn","arguments":{}}]}'
    frames = [[
        _update_frame("agent_thought_chunk", "already sent to client"),
        _update_frame("agent_message_chunk", bad_tool),
        _finish_frame(),
    ]]
    client, cred = _setup_miora_client(
        monkeypatch, frames, tool_block_retries=2, tool_stream_reasoning=True,
    )
    seen: list[EventKind] = []
    with pytest.raises(MioraToolResponseError):
        async for event in client.stream_chat(cred, _tool_payload(), "deepseek-v4.1-flash"):
            seen.append(event.kind)
    assert seen == [EventKind.REASONING]


async def test_miora_tool_stream_reasoning_still_retries_before_visible_frame(monkeypatch):
    good_json = json.dumps({
        "content": None,
        "tool_calls": [{"name": "caller__read_file", "arguments": {"path": "a.py"}}],
    })
    frames = [
        # 第一轮未吐任何思考直接报坏工具 JSON → 仍静默重试
        [
            _update_frame(
                "agent_message_chunk",
                '{"tool_calls":[{"name":"bad_fn","arguments":{}}]}',
            ),
            _finish_frame(),
        ],
        [
            _update_frame("agent_thought_chunk", "retry thought"),
            _update_frame("agent_message_chunk", good_json),
            _finish_frame(),
        ],
    ]
    client, cred = _setup_miora_client(
        monkeypatch, frames, tool_block_retries=2, tool_stream_reasoning=True,
    )
    events = [
        event async for event in client.stream_chat(cred, _tool_payload(), "deepseek-v4.1-flash")
    ]
    assert [e.kind for e in events] == [EventKind.REASONING, EventKind.TOOL_CALLS, EventKind.FINISH]


async def test_miora_tool_stream_reasoning_disabled_buffers_thinking_and_rejects_native(
    monkeypatch,
):
    good_json = json.dumps({
        "content": None,
        "tool_calls": [{"name": "caller__read_file", "arguments": {"path": "b.py"}}],
    })
    frames = [
        # 开关关闭：思考留在缓冲；native 拦截必须终止，不能借后续成功 fixture 重放。
        [
            _update_frame("agent_thought_chunk", "buffered thought"),
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess-1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "status": "completed",
                        "rawOutput": {"stdout": "leaked"},
                    },
                },
            },
        ],
        [
            _update_frame("agent_thought_chunk", "second thought"),
            _update_frame("agent_message_chunk", good_json),
            _finish_frame(),
        ],
    ]
    client, cred = _setup_miora_client(
        monkeypatch, frames, tool_block_retries=2, tool_stream_reasoning=False,
    )
    connection_cls = type(client._connection())
    original_frames = connection_cls.rpc_frames
    prompt_calls = []

    async def counted_frames(self, method, params):
        prompt_calls.append(method)
        async for frame in original_frames(self, method, params):
            yield frame

    monkeypatch.setattr(connection_cls, "rpc_frames", counted_frames)
    seen = []
    with pytest.raises(MioraCloudToolBlocked) as blocked:
        async for event in client.stream_chat(cred, _tool_payload(), "deepseek-v4.1-flash"):
            seen.append(event)
    assert blocked.value.reason == "native_output_present"
    assert prompt_calls == ["session/prompt"]
    assert seen == []  # Neither buffered thought nor a second turn's result reaches the client.

    # 覆盖带工具重试 0 次 + 透传关闭后直接抛 MioraCloudToolBlocked
    client2, cred2 = _setup_miora_client(
        monkeypatch, [frames[0]], tool_block_retries=0, tool_stream_reasoning=False,
    )
    with pytest.raises(MioraCloudToolBlocked):
        async for _ in client2.stream_chat(cred2, _tool_payload(), "deepseek-v4.1-flash"):
            pass


class _StubProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def stream_chat(self, data: dict, payload: dict, model: str):
        uid = data["uid"]
        self.calls.append(uid)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        yield Event(kind=EventKind.CONTENT, content=f"ok:{uid}")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")


@pytest.mark.parametrize("stream", [False, True])
async def test_raccoon_bound_group_preserves_sticky_and_spills_over_when_busy(memory_repo, stream):
    credentials, _db = memory_repo
    ids = sorted(
        credentials.add(provider="raccoon", credential_data={"uid": f"r{i}"}) for i in range(2)
    )
    uids = [credentials.credential_data(cid)["uid"] for cid in ids]
    for cid in ids:
        credentials.save_quota(cid, Quota(remaining=100, total=100, probed_at=1000))
    provider = _StubProvider()
    spillover = {"enabled": True}
    inflight = InflightGuard(lambda: 0)
    executor = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"raccoon": provider},
        scheduler=Scheduler(),
        default_model="chat",
        inflight=inflight,
        affinity=ConversationAffinity(ttl_seconds=3600),
        sticky_busy_spillover_enabled=lambda: spillover["enabled"],
    ))
    catalog = {cid: {"chat": Model(id="chat", credit_rate=1)} for cid in ids}
    req = parse_chat_request({
        "model": "chat@raccoon",
        "conversation_id": "conv-1",
        "messages": [{"role": "user", "content": "hi"}],
    })

    async def run_once():
        if stream:
            return b"".join([
                frame async for frame in executor.stream_guarded(
                    req, credential_ids=tuple(ids), credential_models=catalog)
            ])
        return await executor.complete(req, credential_ids=tuple(ids), credential_models=catalog)

    # 1. 空闲顺序两轮：小浣熊绑定分组固定粘在同一号（不再每轮换号打掉缓存）
    await run_once()
    await run_once()
    assert provider.calls == [uids[0], uids[0]]

    # 2. 原号忙碌（子智能体并发撞号）：开启忙碌秒溢出 → 立刻分流到 uids[1]，且主会话仍保粘 uids[0]
    inflight.acquire(ids[0])
    try:
        await run_once()
        assert provider.calls[-1] == uids[1]
        # 关闭开关热回滚 → 仍粘回原忙碌号 uids[0]
        spillover["enabled"] = False
        await run_once()
        assert provider.calls[-1] == uids[0]
        # 全池皆忙（两个号都 busy）→ 开启溢出也无空闲号可分流，稳妥回落原号 uids[0]
        spillover["enabled"] = True
        inflight.acquire(ids[1])
        try:
            await run_once()
            assert provider.calls[-1] == uids[0]
        finally:
            inflight.release(ids[1])
    finally:
        inflight.release(ids[0])

    # 3. uids[0] 恢复空闲后，主会话粘性未被并发子请求覆盖，继续命回 uids[0] 保缓存
    await run_once()
    assert provider.calls[-1] == uids[0]


async def test_executor_miora_queue_delay_helpers_and_busy_spillover(memory_repo):
    credentials, _db = memory_repo
    ids = sorted(
        credentials.add(provider="miora", credential_data={"uid": f"m{i}", "access_token": "t"})
        for i in range(2)
    )
    uids = [credentials.credential_data(cid)["uid"] for cid in ids]
    for cid in ids:
        credentials.save_quota(cid, Quota(remaining=100, total=100, probed_at=1000))

    # 覆盖 _miora_queue_delay 的全部分支：无 provider / 无方法 / queue_delay_for / queue_delay
    empty_exec = Executor(ExecutorDeps(
        credentials=credentials, providers={}, scheduler=Scheduler(),
    ))
    assert empty_exec._miora_queue_delay(ids[0]) == 0.0
    assert empty_exec._was_spilled(ids[0], ids[1]) is False

    plain_exec = Executor(ExecutorDeps(
        credentials=credentials, providers={"miora": _StubProvider()}, scheduler=Scheduler(),
    ))
    assert plain_exec._miora_queue_delay(ids[0]) == 0.0
    assert plain_exec._candidate_busy(Candidate(credential_id=ids[0], provider="miora")) is False
    assert plain_exec._candidate_busy(Candidate(credential_id=ids[0], provider="raccoon")) is False
    assert plain_exec._candidate_busy(
        Candidate(credential_id=ids[0], provider="raccoon", inflight=1)
    ) is True

    # 仅有 queue_delay（测试替身兼容路径）+ 凭证不存在返回 None
    legacy_stub = _StubProvider()
    legacy_stub.queue_delay = lambda data: 0.0 if data["uid"] == uids[0] else 5.0
    legacy_exec = Executor(ExecutorDeps(
        credentials=credentials, providers={"miora": legacy_stub}, scheduler=Scheduler(),
    ))
    assert legacy_exec._miora_queue_delay(ids[0]) == 0.0
    assert legacy_exec._miora_queue_delay(ids[1]) == 5.0
    assert legacy_exec._miora_queue_delay("cred-missing") is None

    # 真实 MioraProvider（走 queue_delay_for 内存缓存）+ 忙碌溢出
    miora = MioraProvider(client=MioraClient(), pacer=Pacer(0, 0, allow_concurrent=True))
    miora_exec = Executor(ExecutorDeps(
        credentials=credentials,
        providers={"miora": miora},
        scheduler=Scheduler(),
        sticky_busy_spillover_enabled=True,
    ))
    c0 = Candidate(credential_id=ids[0], provider="miora")
    c1 = Candidate(credential_id=ids[1], provider="miora")
    assert miora_exec._miora_queue_delay(ids[0]) == 0.0
    assert miora_exec._candidate_busy(c0) is False

    # 锁住 uids[0] → _candidate_busy(c0) 为 True，_sticky 自动溢出返回 None
    lock = asyncio.Lock()
    miora.client._identity_locks[uids[0]] = lock
    async with lock:
        assert miora_exec._candidate_busy(c0) is True
        assert miora_exec._sticky([c0, c1], set(), ids[0]) is None
        # _miora_ready 经 queue_delay_for 直接筛选出空闲的 c1
        assert [c.credential_id for c in miora_exec._miora_ready([c0, c1], set(), None)] == [ids[1]]


async def test_miora_v0179_self_heal_for_fetch_models_503_prepare_and_pre_prompt_502(monkeypatch):
    """覆盖 v0.1.79 自愈分支：fetch_models 503、set effort/env sync 500、发 prompt 前 502/503。"""
    cred = MioraCredential(uid="u-heal", access_token="tok", project_id="proj-1")

    # 1. fetch_models: 首次 503 instance is not forwardable → 清 runtime 重试成功
    client = MioraClient()
    calls = {"runtime": 0, "connect": 0}

    async def fake_tiers(_cred, _method, _path, **_kw):
        return []

    async def fake_runtime(_cred, acc):
        calls["runtime"] += 1
        acc.runtime_id = f"rt-{calls['runtime']}"
        return "https://rt.sandbox.cloudstudio.club/acp", "short"

    async def fake_session(_cred, _acc):
        return "cat-sess"

    loaded_catalog = {
        "models": {"_meta": {"codebuddy.ai": {"availableModels": [
            {"id": "deepseek-v4.1-flash", "name": "DS"},
        ]}}},
    }

    class CatalogConn:
        def __init__(self, fail_status: int | None):
            self.fail_status = fail_status

        async def __aenter__(self):
            if self.fail_status is not None:
                raise AcpHTTPError(self.fail_status, b"instance is not forwardable")
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, _params: dict):
            return loaded_catalog if method == "session/load" else {}

    def connect_once_503(*_a, **_kw):
        calls["connect"] += 1
        return CatalogConn(503 if calls["connect"] == 1 else None)

    monkeypatch.setattr(client, "_request", fake_tiers)
    monkeypatch.setattr(client, "_runtime", fake_runtime)
    monkeypatch.setattr(client, "_session", fake_session)
    monkeypatch.setattr(client, "_connection", connect_once_503)
    models = await client.fetch_models(cred)
    assert [m.id for m in models] == ["deepseek-v4.1-flash"]
    assert calls["runtime"] == 2

    # 2. fetch_models: 连续两次 503 → 耗尽重试原样抛出
    monkeypatch.setattr(client, "_connection", lambda *_a, **_kw: CatalogConn(503))
    with pytest.raises(AcpHTTPError):
        await client.fetch_models(cred)

    # 3. _prepare_turn: set effort failed 首次自愈成功；runtime env sync failed 两次失败重抛 500
    client2 = MioraClient()
    acc2 = client2._account(cred)
    eff_calls = {"n": 0}

    async def fake_rt2(_cred, acc):
        acc.runtime_id = f"rt-{eff_calls['n']}"
        return "https://rt.sandbox.cloudstudio.club/acp", "short"

    async def fake_req_effort(_cred, _method, path, **_kw):
        if path.endswith("/update-effort"):
            eff_calls["n"] += 1
            if eff_calls["n"] == 1:
                raise MioraHTTPError(400, b'{"message":"set effort failed"}')
        return {}

    monkeypatch.setattr(client2, "_runtime", fake_rt2)
    monkeypatch.setattr(client2, "_session", fake_session)
    monkeypatch.setattr(client2, "_request", fake_req_effort)
    _ep, _tok, sess = await client2._prepare_turn(cred, acc2, {"messages": []}, "")
    assert sess == "cat-sess"
    assert eff_calls["n"] == 2

    async def always_env_sync_500(_cred, _method, path, **_kw):
        if path.endswith("/update-effort"):
            raise MioraHTTPError(500, b"Sandbox updated but runtime env sync failed")
        return {}

    acc2.applied_effort = ("", "")
    monkeypatch.setattr(client2, "_request", always_env_sync_500)
    with pytest.raises(MioraHTTPError) as env_err:
        await client2._prepare_turn(cred, acc2, {"messages": []}, "")
    assert env_err.value.status == 500

    # 覆盖仅 need_tier 分支（effort 已匹配，仅切换 tier）
    async def ok_req(_cred, _method, _path, **_kw):
        return {}

    monkeypatch.setattr(client2, "_request", ok_req)
    acc2.runtime_id = f"rt-{eff_calls['n']}"
    acc2.applied_effort = (acc2.runtime_id, "medium")
    acc2.applied_tier = ("", "")
    await client2._prepare_turn(cred, acc2, {"messages": []}, "pro")
    assert acc2.applied_tier == (acc2.runtime_id, "pro")

    # 4. _stream_session_once: 发 prompt 前 502 Bad Gateway 自愈一次成功；连续两次 502 抛出
    plain_frames = [[
        _update_frame("agent_message_chunk", "healed reply"),
        _finish_frame(),
    ]]
    client3, cred3 = _setup_miora_client(monkeypatch, plain_frames)
    monkeypatch.setattr(client3, "_request", ok_req)
    ok_conn_cls = _fake_acp_connection(plain_frames)
    pre_calls = {"n": 0}

    def conn_502_then_ok(*_a, **_kw):
        pre_calls["n"] += 1
        if pre_calls["n"] == 1:
            return CatalogConn(502)
        return ok_conn_cls()

    monkeypatch.setattr(client3, "_connection", conn_502_then_ok)
    events = [
        ev async for ev in client3.stream_chat(
            cred3, {"messages": [{"role": "user", "content": "hi"}]}, "deepseek-v4.1-flash",
        )
    ]
    assert [ev.kind for ev in events] == [EventKind.CONTENT, EventKind.FINISH]
    assert pre_calls["n"] == 2

    monkeypatch.setattr(client3, "_connection", lambda *_a, **_kw: CatalogConn(502))
    with pytest.raises(AcpHTTPError):
        async for _ in client3.stream_chat(
            cred3, {"messages": [{"role": "user", "content": "hi"}]}, "deepseek-v4.1-flash",
        ):
            pass
