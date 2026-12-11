"""方案 A 多渠道工具分流：携带客户端 tools 且未强制绑定 Miora 时优先原生 tools 渠道。"""

from __future__ import annotations

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import Executor, ExecutorDeps
from src.engine.inflight import InflightGuard
from src.engine.scheduler import Scheduler
from src.provider.base import ErrKind, Event, EventKind, Quota, UpstreamHTTPError

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_status",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
    }
]


class _StubHTTPError(UpstreamHTTPError):
    @staticmethod
    def classify_status(status: int, _body: bytes = b"") -> ErrKind:
        return ErrKind.SOFT if status == 429 else ErrKind.OTHER


class _StubProvider:
    def __init__(self, name: str, *, fail_once: bool = False) -> None:
        self.name = name
        self.fail_once = fail_once
        self.calls: list[str] = []

    async def stream_chat(self, data, _payload, _model):
        self.calls.append(data["uid"])
        if self.fail_once and len(self.calls) == 1:
            raise _StubHTTPError(429, b"busy")
        yield Event(kind=EventKind.CONTENT, content=f"from:{self.name}")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")


def _setup(memory_repo, *, native_fail_once: bool = False, pin_miora: bool = False):
    credentials, _db = memory_repo
    miora = _StubProvider("miora")
    native = _StubProvider("codearts", fail_once=native_fail_once)

    # 故意把 Miora 权重调高，确保「不偏置时一定会先选 Miora」。
    miora_id = credentials.add(provider="miora", credential_data={"uid": "m1"})
    native_id = credentials.add(provider="codearts", credential_data={"uid": "c1"})
    credentials.save_quota(miora_id, Quota(remaining=100, total=100, probed_at=1_000))
    credentials.save_quota(native_id, Quota(remaining=100, total=100, probed_at=1_000))
    credentials.set_routing_weight(miora_id, 50)
    if pin_miora:
        credentials.set_pinned(miora_id)

    executor = Executor(
        ExecutorDeps(
            credentials=credentials,
            providers={"miora": miora, "codearts": native},
            scheduler=Scheduler(),
            default_model="shared-model",
            inflight=InflightGuard(lambda: 0),
            model_aliases={
                "miora": {"shared-model": "shared-model"},
                "codearts": {"shared-model": "shared-model"},
            },
        )
    )
    return executor, miora, native, miora_id, native_id


@pytest.mark.parametrize("stream", [False, True])
async def test_unbound_request_with_active_tools_prefers_native_provider(memory_repo, stream):
    executor, miora, native, _, _ = _setup(memory_repo)
    req = parse_chat_request({
        "model": "shared-model",
        "messages": [{"role": "user", "content": "check"}],
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": stream,
    })
    if stream:
        body = b"".join([frame async for frame in executor.stream_guarded(req)])
        assert b"from:codearts" in body
    else:
        res = await executor.complete(req)
        assert res["choices"][0]["message"]["content"] == "from:codearts"
    assert native.calls == ["c1"]
    assert miora.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"tools": []},
        {"tools": TOOLS, "tool_choice": "none"},
    ],
)
async def test_without_active_tools_keeps_normal_miora_scheduling(memory_repo, extra):
    executor, miora, native, _, _ = _setup(memory_repo)
    req = parse_chat_request({
        "model": "shared-model",
        "messages": [{"role": "user", "content": "hello"}],
        **extra,
    })
    res = await executor.complete(req)
    assert res["choices"][0]["message"]["content"] == "from:miora"
    assert miora.calls == ["m1"]
    assert native.calls == []


async def test_forced_miora_or_provider_binding_still_uses_miora(memory_repo):
    executor, miora, native, _, _ = _setup(memory_repo)
    forced_req = parse_chat_request({
        "model": "shared-model@miora",
        "messages": [{"role": "user", "content": "check"}],
        "tools": TOOLS,
    })
    res1 = await executor.complete(forced_req)
    assert res1["choices"][0]["message"]["content"] == "from:miora"

    bound_req = parse_chat_request({
        "model": "shared-model",
        "messages": [{"role": "user", "content": "check"}],
        "tools": TOOLS,
    })
    res2 = await executor.complete(bound_req, provider_binding="miora")
    assert res2["choices"][0]["message"]["content"] == "from:miora"
    assert native.calls == []
    assert miora.calls == ["m1", "m1"]


async def test_pinned_miora_is_respected_even_with_tools(memory_repo):
    executor, miora, native, _, _ = _setup(memory_repo, pin_miora=True)
    req = parse_chat_request({
        "model": "shared-model",
        "messages": [{"role": "user", "content": "check"}],
        "tools": TOOLS,
    })
    res = await executor.complete(req)
    assert res["choices"][0]["message"]["content"] == "from:miora"
    assert miora.calls == ["m1"]
    assert native.calls == []


async def test_falls_back_to_miora_when_native_provider_fails(memory_repo):
    executor, miora, native, _, _ = _setup(memory_repo, native_fail_once=True)
    req = parse_chat_request({
        "model": "shared-model",
        "messages": [{"role": "user", "content": "check"}],
        "tools": TOOLS,
    })
    res = await executor.complete(req)
    assert res["choices"][0]["message"]["content"] == "from:miora"
    assert native.calls == ["c1"]
    assert miora.calls == ["m1"]
