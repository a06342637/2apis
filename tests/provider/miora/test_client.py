from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest

from src.provider.base import (
    ErrKind,
    EventKind,
    InvalidModelName,
    Model,
    UpstreamIncompleteResponse,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
    UpstreamTurnFailure,
)
from src.provider.miora import client as mod
from src.provider.miora.acp import AcpHTTPError
from src.provider.miora.client import (
    MioraCapabilityError,
    MioraClient,
    MioraHTTPError,
    catalog_models,
    default_tier,
    native_tool_update,
    validate_acp_link,
    validate_payload,
)
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import MioraToolRequestError

HOST = "https://miora.design"
LINK = {"url": "https://test.sandbox.cloudstudio.club/acp", "token": "short-ticket"}
RAW = {
    "models": {
        "_meta": {
            "codebuddy.ai": {
                "availableModels": [
                    {
                        "id": "hy4flash-free",
                        "name": "Hy4 flash",
                        "maxInputTokens": 100,
                        "maxOutputTokens": 20,
                        "supportsImages": True,
                        "supportsReasoning": True,
                    },
                    {"id": "primary-model"},
                ]
            }
        }
    }
}
TIERS = [
    {
        "category": "recommend",
        "modelId": "hy4flash-free",
        "tierKey": "hy4flash-free",
        "billingFactor": 0,
    },
    {
        "category": "tier",
        "modelId": "primary-model",
        "tierKey": "pro",
        "billingFactor": 3,
        "locales": {"zh-CN": {"name": "进阶"}},
    },
]


def update(kind, content=None, *, session="session", meta=None):
    item = {"sessionUpdate": kind}
    if content is not None:
        item["content"] = {"type": "text", "text": content}
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session, "_meta": meta, "update": item},
    }


class FakeAcp:
    entered = []
    calls = []
    frames = [update("agent_message_chunk", "answer"), {"result": {"stopReason": "end_turn"}}]
    failures = []

    def __init__(self, client, endpoint, token, *, post_client=None, control_client=None):
        self.endpoint = endpoint
        self.token = token

    async def __aenter__(self):
        if self.failures:
            raise self.failures.pop(0)
        self.entered.append((self.endpoint, self.token))
        return self

    async def __aexit__(self, *args):
        self.calls.append(("close", {}))

    async def call(self, method, params):
        self.calls.append((method, params))
        return RAW if method == "session/load" else {}

    async def notify(self, method, params):
        self.calls.append((method, params))

    async def rpc_frames(self, method, params):
        self.calls.append((method, params))
        for frame in self.frames:
            yield frame


@pytest.fixture()
def acp(monkeypatch):
    FakeAcp.entered = []
    FakeAcp.calls = []
    FakeAcp.failures = []
    FakeAcp.frames = [
        update("agent_message_chunk", "answer"),
        {"result": {"stopReason": "end_turn"}},
    ]
    monkeypatch.setattr(mod, "AcpConnection", FakeAcp)

    async def public(host):
        assert host.endswith((".sandbox.cloudstudio.club", ".agentos-app.space"))

    monkeypatch.setattr(mod, "ensure_public_host", public)
    return FakeAcp


@pytest.fixture()
def api():
    requests = []

    def handle(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/tiers"):
            data = TIERS
        elif path.endswith("/workflow/list"):
            data = {"list": [{"title": mod.PROJECT_TITLE, "id": "project"}]}
        elif "/runtimes/by-project/" in path:
            data = {"runtimeId": "runtime"}
        elif path.endswith("/runtimes/runtime"):
            data = {"links": {"acpLink": LINK}}
        elif path.endswith("/cloud-agent/sessions"):
            data = {"sessionId": "session"}
        else:
            data = {}
        return httpx.Response(200, json={"code": 0, "data": data})

    return requests, httpx.MockTransport(handle)


async def test_models_and_text_stream_reuse_project_runtime_catalog(acp, api):
    requests, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        cred = MioraCredential("long", uid="account")
        assert len(await client.fetch_models(cred)) == 3
        assert len(await client.fetch_models(cred)) == 3
        events = [
            e
            async for e in client.stream_chat(
                cred, {"messages": [{"role": "user", "content": "hi"}]}, "hy4flash-free"
            )
        ]
        assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.FINISH]
        assert events[0].content == "answer"
        assert len([r for r in requests if r.url.path.endswith("/workflow/list")]) == 1
        assert len([r for r in requests if "/by-project/" in r.url.path]) == 1
        assert len([r for r in requests if r.url.path.endswith("/sessions")]) == 2
        assert all(r.headers["Authorization"] == "Bearer long" for r in requests)
        assert any(
            c[0] == "session/set_model" and c[1]["modelId"] == "hy4flash-free" for c in acp.calls
        )
        await client.aclose()


async def test_parallel_turns_use_fresh_sessions_and_filter_foreign_updates(acp, api, monkeypatch):
    requests, transport = api
    sessions = {}
    active = set()
    submitted = []
    paired = asyncio.Event()

    async def handle(request):
        response = await transport.handle_async_request(request)
        if not request.url.path.endswith("/cloud-agent/sessions"):
            return response
        session = json.loads(request.content)["clientInstanceId"]
        assert session not in sessions
        sessions[session] = request.headers["Authorization"]
        return httpx.Response(200, json={"code": 0, "data": {"sessionId": session}})

    async def frames(self, method, params):
        assert method == "session/prompt"
        session = params["sessionId"]
        owner = sessions[session]
        assert owner not in active
        active.add(owner)
        submitted.append(session)
        if len(active) == 2:
            paired.set()
        await asyncio.wait_for(paired.wait(), timeout=5)
        text = params["prompt"][0]["text"].split("Conversation JSON:\n", 1)[1]
        messages = json.loads(text)
        assert len(messages) == 1
        label = messages[0]["content"]
        assert owner == "Bearer " + label[0]
        yield update("agent_message_chunk", "foreign", session="unrelated")
        yield update("agent_message_chunk", label, session=session)
        active.remove(owner)
        yield {"result": {"stopReason": "end_turn"}}

    monkeypatch.setattr(acp, "rpc_frames", frames)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)

        async def ask(label):
            cred = MioraCredential(label[0], uid=label[0])
            body = {"messages": [{"role": "user", "content": label}]}
            events = [e async for e in client.stream_chat(cred, body, "hy4flash-free")]
            return "".join(e.content for e in events if e.kind == EventKind.CONTENT)

        labels = ['A-one "例"\n', "A-two", "B-one"]
        assert await asyncio.gather(*(ask(label) for label in labels)) == labels
        assert len(set(submitted)) == len(submitted) == 3
        assert not active
        assert sum(r.url.path.endswith("/sessions") for r in requests) == len(sessions)
        loaded = [p["sessionId"] for m, p in acp.calls if m == "session/load"]
        assert sorted(loaded) == sorted(sessions)
        assert sum(m == "close" for m, _ in acp.calls) == len(sessions)
        await client.aclose()


async def test_missing_catalog_snapshot_discards_session_and_recovers(acp, api, monkeypatch):
    requests, transport = api
    original_call = acp.call
    snapshots = iter([RAW, {}, RAW])

    async def load_snapshot(self, method, params):
        result = await original_call(self, method, params)
        return next(snapshots) if method == "session/load" else result

    monkeypatch.setattr(acp, "call", load_snapshot)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        credential = MioraCredential("long", uid="account")
        assert await client.fetch_models(credential)
        account = client._account(credential)
        previous = list(account.models)
        assert account.catalog_session_id and account.runtime_id

        with pytest.raises(UpstreamProtocolViolation, match="缺少模型目录"):
            await client.fetch_models(credential)
        assert account.catalog_session_id == account.runtime_id == ""
        assert account.models == previous
        assert len([r for r in requests if r.url.path.endswith("/sessions")]) == 1

        assert await client.fetch_models(credential) == previous
        assert account.catalog_session_id and account.runtime_id
        assert len([r for r in requests if r.url.path.endswith("/sessions")]) == 2
        assert len([r for r in requests if "/by-project/" in r.url.path]) == 2
        assert not any(method == "session/prompt" for method, _ in acp.calls)


async def test_untrusted_catalog_link_discards_reference_but_never_connects(acp, api, monkeypatch):
    _, transport = api
    credential = MioraCredential("fixture", uid="account")
    original_request = mod.MioraClient._request
    offer_untrusted = False

    async def request(self, cred, method, path, **kwargs):
        if offer_untrusted and path.endswith("/runtimes/runtime"):
            return {"links": {"acpLink": {"url": "https://untrusted.invalid/acp",
                                        "token": LINK["token"]}}}
        return await original_request(self, cred, method, path, **kwargs)

    monkeypatch.setattr(mod.MioraClient, "_request", request)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        models = await client.fetch_models(credential)
        account = client._account(credential)
        assert account.runtime_id and account.catalog_session_id
        entered = list(acp.entered)
        offer_untrusted = True
        with pytest.raises(UpstreamProtocolViolation, match="不受信任的 ACP 通路"):
            await client.fetch_models(credential)
        assert acp.entered == entered
        assert not account.runtime_id and not account.catalog_session_id
        assert account.models == models
        offer_untrusted = False
        assert await client.fetch_models(credential) == models
        assert len(acp.entered) == len(entered) + 1


async def test_stream_cold_models_tier_effort_and_other_session_filter(acp, api):
    _, transport = api
    acp.frames = [
        update("agent_message_chunk", "wrong", session="other"),
        update("agent_thought_chunk", "think"),
        update("agent_message_chunk", "answer"),
        {"result": {"stopReason": "end_turn"}},
    ]
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        cred = MioraCredential("long", uid="account", project_id="fixed-project")
        events = [
            e
            async for e in client.stream_chat(
                cred,
                {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "high"},
                "miora-pro",
            )
        ]
        assert [e.content for e in events if e.content] == ["think", "answer"]
        assert events[-1].finish_reason == "stop"
        with pytest.raises(InvalidModelName):
            _ = [e async for e in client.stream_chat(cred, {"messages": []}, "unknown")]


@pytest.mark.parametrize(
    "reply,tool_call",
    [
        ('{"content":null,"tool_calls":[{"name":"read_file","arguments":{"path":"a"}}]}', True),
        ('{"content":"answer","tool_calls":[]}', False),
    ],
)
async def test_tool_response_bridge(acp, api, reply, tool_call):
    _, transport = api
    acp.frames = [update("agent_message_chunk", reply), {"result": {"stopReason": "end_turn"}}]
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        events = [
            e
            async for e in client.stream_chat(
                MioraCredential("long"),
                {
                    "messages": [{"role": "user", "content": "read a"}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "parameters": {
                                    "type": "object",
                                    "properties": {"path": {"type": "string"}},
                                },
                            },
                        }
                    ],
                },
                "hy4flash-free",
            )
        ]
        assert events[-1].finish_reason == ("tool_calls" if tool_call else "stop")
        assert any(e.kind == EventKind.TOOL_CALLS for e in events) == tool_call


@pytest.mark.parametrize("failure", ["cloud_tool", "missing_finish", "oversized"])
async def test_fail_closed_and_cancel(acp, api, monkeypatch, failure):
    _, transport = api
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    if failure == "cloud_tool":
        acp.frames = [update("tool_call")]
    elif failure == "missing_finish":
        acp.frames = [update("agent_message_chunk", "partial")]
    else:
        payload["tools"] = [{"type": "function", "function": {"name": "read_file"}}]
        acp.frames = [update("agent_message_chunk", "too big")]
        monkeypatch.setattr(mod, "MAX_TOOL_RESPONSE_CHARS", 1)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(UpstreamProtocolViolation):
            _ = [
                e
                async for e in client.stream_chat(MioraCredential("long"), payload, "hy4flash-free")
            ]
        assert any(method == "session/cancel" for method, _ in acp.calls)


@pytest.mark.parametrize("emitted", [False, True])
@pytest.mark.parametrize("with_tools", [False, True])
async def test_cloud_tool_block_cancels_without_replaying_turn(
    acp, api, caplog, emitted, with_tools
):
    requests, transport = api
    credential = MioraCredential("long", uid="account")
    acp.frames = ([update("agent_thought_chunk", "progress")] if emitted else []) + [
        update("tool_call", "private native tool arguments"),
        update("agent_message_chunk", "must not escape"),
    ]
    payload = {"messages": []}
    if with_tools:
        payload["tools"] = [{"type": "function", "function": {"name": "add"}}]
    seen = []
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(mod.MioraCloudToolBlocked) as blocked:
            async for event in client.stream_chat(credential, payload, "hy4flash-free"):
                seen.append(event.kind)
        assert blocked.value.error_code == "upstream_tool_blocked"
        assert caplog.messages == [
            "Miora ACP turn blocked: upstream_tool_blocked "
            f"(client_functions={with_tools} reason=invalid_tool_id pending=0)"
        ]
        assert seen == ([EventKind.REASONING] if emitted else [])
        assert sum(r.url.path.endswith("/sessions") for r in requests) == 2
        assert [method for method, _ in acp.calls].count("session/prompt") == 1
        assert [method for method, _ in acp.calls].count("session/cancel") == 1
        assert not client._account(credential).lock.locked()
        await client.aclose()


@pytest.mark.parametrize("with_tools,answer", [
    (False, None), (False, " \n"), (True, None), (True, "  "),
    (True, '{"content":null,"tool_calls":[]}'),
    (True, '{"content":" ","tool_calls":[]}'),
])
@pytest.mark.parametrize("stop_reason", ["end_turn", "length"])
async def test_empty_turn_is_not_a_success(acp, api, with_tools, answer, stop_reason):
    _, transport = api
    payload = {"messages": []}
    if with_tools:
        payload["tools"] = [{"type": "function", "function": {"name": "add"}}]
    usage = update("usage_update")
    usage["params"]["update"]["usage"] = {"inputTokens": 4, "outputTokens": 2}
    acp.frames = [update("agent_thought_chunk", "thinking"), usage]
    if answer is not None:
        acp.frames.append(update("agent_message_chunk", answer))
    acp.frames.append({"result": {"stopReason": stop_reason}})
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        seen = []
        with pytest.raises(mod.MioraEmptyResponse, match="no answer content"):
            async for event in client.stream_chat(
                    MioraCredential("long"), payload, "hy4flash-free"):
                seen.append(event)
        assert all(event.kind not in (EventKind.FINISH, EventKind.TOOL_CALLS) for event in seen)
        assert any(event.kind == EventKind.USAGE for event in seen)
        assert [method for method, _ in acp.calls].count("session/prompt") == 1
        assert [method for method, _ in acp.calls].count("session/cancel") == 0
        await client.aclose()


async def test_generator_close_cancels_upstream(acp, api):
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        stream = client.stream_chat(MioraCredential("long"), {"messages": []}, "hy4flash-free")
        assert (await anext(stream)).kind == EventKind.CONTENT
        await stream.aclose()
        await asyncio.sleep(0)
    assert any(method == "session/cancel" for method, _ in acp.calls)


@pytest.mark.parametrize("reason", ["cancelled", "canceled"])
@pytest.mark.parametrize("partial", [False, True])
async def test_upstream_cancel_preserves_partial_output_but_never_reports_success(
    acp, api, reason, partial
):
    _, transport = api
    acp.frames = ([update("agent_message_chunk", "partial answer")] if partial else []) + [
        {"result": {"stopReason": reason}},
    ]
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        credential = MioraCredential("long", uid="account")
        seen = []
        with pytest.raises(UpstreamTurnFailure, match="未成功结束") as caught:
            async for event in client.stream_chat(credential, {"messages": []}, "hy4flash-free"):
                seen.append(event)
        assert [event.content for event in seen if event.kind == EventKind.CONTENT] == (
            ["partial answer"] if partial else [])
        assert all(event.kind == EventKind.CONTENT for event in seen)
        assert caught.value.error_code == "upstream_incomplete_response"
        assert not any(event.kind == EventKind.FINISH for event in seen)
        assert any(method == "session/cancel" for method, _ in acp.calls)
        assert client._account(credential).users == 0
        assert not client._account(credential).lock.locked()
        await client.aclose()


@pytest.mark.parametrize("failure", [
    {"result": {"stopReason": "cancelled"}},
    {"error": {"code": -32000, "message": "Bearer private-token"}},
])
async def test_upstream_error_never_releases_buffered_tool_proposals(acp, api, failure):
    _, transport = api
    acp.frames = [update("agent_message_chunk",
        '{"content":null,"tool_calls":[{"name":"constant","arguments":{}}]}'), failure]
    payload = {"messages": [], "tool_choice": "required", "tools": [
        {"type": "function", "function": {"name": "constant", "parameters": {"type": "object"}}},
    ]}
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        seen = []
        with pytest.raises(UpstreamTurnFailure, match="未成功结束") as caught:
            async for event in client.stream_chat(
                MioraCredential("long"), payload, "hy4flash-free"
            ):
                seen.append(event)
        assert seen == []
        assert "private-token" not in caught.value.public_message
        assert any(method == "session/cancel" for method, _ in acp.calls)
        await client.aclose()


@pytest.mark.parametrize("loaded_mode,selected_mode", [
    ("bypassPermissions", None), ("acceptEdits", None),
    ("default", "acceptEdits"), ("default", "default"),
])
async def test_inference_disables_native_tool_auto_approval(
    acp, api, monkeypatch, loaded_mode, selected_mode,
):
    _, transport = api
    call = acp.call

    async def loaded(self, method, params):
        result = await call(self, method, params)
        if method == "session/load":
            return {**result, "modes": {"currentModeId": loaded_mode}}
        if method == "session/set_model" and selected_mode is not None:
            return {**result, "modes": {"currentModeId": selected_mode}}
        return result

    monkeypatch.setattr(acp, "call", loaded)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        events = [e async for e in client.stream_chat(MioraCredential("long"), {
            "messages": [], "tools": [{"type": "function", "function": {"name": "inspect"}}],
        }, "hy4flash-free")]
    assert [(event.kind, event.content) for event in events] == [
        (EventKind.CONTENT, "answer"), (EventKind.FINISH, None),
    ]
    methods = [method for method, _ in acp.calls]
    if loaded_mode == selected_mode == "default":
        assert "session/set_mode" not in methods
    else:
        assert methods.count("session/set_mode") == 1
        assert methods.index("session/set_model") < methods.index("session/set_mode")
        assert methods.index("session/set_mode") < methods.index("session/prompt")
        assert ("session/set_mode", {"sessionId": "session", "modeId": "default"}) in acp.calls


async def test_inference_does_not_send_prompt_if_auto_approval_remains_on(acp, api, monkeypatch):
    _, transport = api
    call = acp.call

    async def still_unsafe(self, method, params):
        result = await call(self, method, params)
        if method in {"session/set_model", "session/set_mode"}:
            return {"modes": {"currentModeId": "bypassPermissions"}}
        return result

    monkeypatch.setattr(acp, "call", still_unsafe)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        cred = MioraCredential("long")
        with pytest.raises(UpstreamProtocolViolation, match="未关闭云端工具自动审批"):
            stream = client.stream_chat(cred, {"messages": []}, "hy4flash-free")
            _ = [event async for event in stream]
        assert not client._account(cred).runtime_id
    assert not any(method == "session/prompt" for method, _ in acp.calls)
    assert any(method == "close" for method, _ in acp.calls)


async def test_native_model_without_subagent_tier(acp, api):
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        cred = MioraCredential("long")
        account = client._account(cred)
        account.models = [Model("gpt-6.1-sol")]
        account.selections = {"gpt-6.1-sol": ("gpt-6.1-sol", "")}
        events = [e async for e in client.stream_chat(cred, {"messages": []}, "gpt-6.1-sol")]
        assert events[-1].finish_reason == "stop"


async def test_same_account_project_aliases_share_lock_and_effort_is_reset(acp, api):
    requests, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        automatic = MioraCredential("long", uid="same")
        explicit = MioraCredential("long", uid="same", project_id="project")
        different = MioraCredential("long", uid="different", project_id="project")
        account = client._account(automatic)
        alias = client._account(explicit)
        assert account.lock is alias.lock
        assert account.lock is not client._account(different).lock
        account.models = alias.models = [Model("native")]
        account.selections = alias.selections = {"native": ("native", "")}
        account.default_tier = alias.default_tier = "observed-default"
        for credential, effort in ((automatic, "high"), (explicit, None)):
            payload = {"messages": [], "reasoning_effort": effort}
            _ = [event async for event in client.stream_chat(credential, payload, "native")]
        effort_bodies = [
            json.loads(request.content)
            for request in requests
            if request.url.path.endswith("/update-effort")
        ]
        assert effort_bodies == [{"effort": "high"}, {"effort": "medium"}]
        tier_bodies = [
            json.loads(request.content)
            for request in requests
            if request.url.path.endswith("/update-subagent-models")
        ]
        assert tier_bodies == [{"tierKey": "observed-default"}]


async def test_idle_project_alias_eviction_keeps_shared_identity_lock(monkeypatch):
    monkeypatch.setattr(mod, "MAX_ACCOUNTS", 1)
    client = MioraClient()
    first = MioraCredential("long", uid="same")
    alias = MioraCredential("long", uid="same", project_id="project")
    first_account = client._account(first)
    async with client._using_account(alias) as alias_account:
        assert alias_account.lock is first_account.lock
        assert client._identity_locks["same"] is alias_account.lock
        assert len(client._accounts) == 1
    await client.aclose()


@pytest.mark.parametrize(
    "tiers,expected",
    [
        (None, ""),
        ([], ""),
        ([None, {}], ""),
        ([{"isDefault": True, "tierKey": ""}], ""),
        ([{"isDefault": True, "tierKey": "observed"}], "observed"),
    ],
)
def test_default_tier_uses_only_observed_catalog(tiers, expected):
    assert default_tier(tiers) == expected


async def test_account_lru_pins_active_users_and_locks(monkeypatch):
    monkeypatch.setattr(mod, "MAX_ACCOUNTS", 1)
    client = MioraClient()
    a, b, c = (MioraCredential("token", uid=uid) for uid in ("a", "b", "c"))
    async with client._using_account(a) as first:
        async with client._using_account(b):
            assert len(client._accounts) == 2
            assert client._account(a) is first
        assert len(client._accounts) == 1
    old = client._account(b)
    await old.lock.acquire()
    async with client._using_account(c):
        assert client._account(b) is old
    old.lock.release()
    client._trim_accounts()
    assert len(client._accounts) == 1
    await client.aclose()


@pytest.mark.parametrize(
    "key,value",
    [
        ("temperature", 0.5),
        ("top_p", 0.2),
        ("presence_penalty", 1),
        ("frequency_penalty", 1),
        ("stop", []),
        ("logprobs", False),
        ("top_logprobs", 0),
        ("logit_bias", {}),
        ("seed", 0),
        ("response_format", {}),
        ("reasoning_effort", "ultra"),
    ],
)
def test_unsupported_payload_is_rejected(key, value):
    with pytest.raises(InvalidModelName):
        validate_payload({key: value})


def test_default_payload_parameters():
    validate_payload(
        {
            "temperature": 1,
            "top_p": 1,
            "presence_penalty": 0,
            "frequency_penalty": None,
            "stop": None,
            "reasoning_effort": "low",
            "modalities": ["text"],
            "audio": None,
            "prediction": None,
            "metadata": {},
            "user": "client-user",
            "store": False,
        }
    )


@pytest.mark.parametrize(
    "extra,kind",
    [
        ({"modalities": ["audio"]}, ErrKind.CAPABILITY),
        ({"modalities": ["text", "audio"]}, ErrKind.CAPABILITY),
        ({"modalities": []}, ErrKind.CAPABILITY),
        ({"modalities": "text"}, ErrKind.INVALID),
        ({"modalities": [None]}, ErrKind.INVALID),
        ({"audio": {}}, ErrKind.CAPABILITY),
        ({"prediction": {"type": "content", "content": "x"}}, ErrKind.INVALID),
    ],
)
async def test_unsupported_outputs_are_rejected_before_network(extra, kind):
    calls = []

    def unexpected(request):
        calls.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises((MioraCapabilityError, MioraToolRequestError)) as caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long"), {"messages": [], **extra}, "hy4flash-free"
                )
            ]
        assert caught.value.kind() == kind
    assert calls == []


@pytest.mark.parametrize(
    "content",
    [None, "plain", [], [{"type": "text", "text": "a"}, {"type": "input_text", "text": "b"}]],
)
def test_text_content_is_supported_for_user_and_tool_results(content):
    validate_payload(
        {"messages": [{"role": "user", "content": content}, {"role": "tool", "content": content}]}
    )


@pytest.mark.parametrize("kind", ["image_url", "image", "input_image", "input_audio", "file"])
async def test_non_text_content_rejected_before_any_network(kind):
    calls = []

    def unexpected(request):
        calls.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        payload = {"messages": [{"role": "user", "content": [{"type": kind}]}]}
        with pytest.raises(MioraCapabilityError) as caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long"), payload, "hy4flash-free"
                )
            ]
        assert caught.value.kind() == ErrKind.CAPABILITY
    assert calls == []


@pytest.mark.parametrize(
    "messages",
    [
        None,
        {},
        [None],
        ["invalid"],
        [{"content": True}],
        [{"content": {"type": "text", "text": "x"}}],
        [{"content": [None]}],
        [{"content": [{}]}],
        [{"content": [{"type": 1}]}],
        [{"content": [{"type": "text"}]}],
        [{"content": [{"type": "input_text", "text": 1}]}],
    ],
)
def test_malformed_content_is_invalid_request(messages):
    with pytest.raises(MioraToolRequestError) as caught:
        validate_payload({"messages": messages})
    assert caught.value.kind() == ErrKind.INVALID


@pytest.mark.parametrize(
    "link",
    [
        None,
        {},
        {"url": "https://x:invalid/acp", "token": "x"},
        {"url": "https://[invalid/acp", "token": "x"},
        {"url": "http://x.sandbox.cloudstudio.club/acp", "token": "x"},
        {"url": "http://x.ap-johorbahru.agentos-app.space/acp", "token": "x"},
        {"url": "https://agentos-app.space/acp", "token": "x"},
        {"url": "https://evil-agentos-app.space/acp", "token": "x"},
        {"url": "https://evil.example/acp", "token": "x"},
        {"url": "https://user:password@x.sandbox.cloudstudio.club/acp", "token": "x"},
        {"url": "https://x.sandbox.cloudstudio.club:443/wrong", "token": "x"},
        {"url": "https://x.sandbox.cloudstudio.club:444/acp", "token": "x"},
        {"url": "https://x.sandbox.cloudstudio.club/acp?x=1", "token": "x"},
        {"url": "https://x.sandbox.cloudstudio.club/acp#x", "token": "x"},
        {"url": "https://x.sandbox.cloudstudio.club/acp", "token": ""},
    ],
)
async def test_untrusted_runtime_link(link):
    with pytest.raises(UpstreamProtocolViolation):
        await validate_acp_link(link)


async def test_official_runtime_link(acp):
    assert await validate_acp_link(LINK) == (LINK["url"], LINK["token"])
    agentos = {
        "url": "https://65225-box.ap-johorbahru.agentos-app.space/acp",
        "token": "short-token",
    }
    assert await validate_acp_link(agentos) == (agentos["url"], agentos["token"])


@pytest.mark.parametrize(
    "data,expect",
    [
        ({"totalAmount": "10", "usedAmount": "3"}, (7, 10)),
        ({"totalAmount": "10", "usedAmount": "20"}, (0, 10)),
        ({}, None),
        ({"totalAmount": None, "usedAmount": "3"}, None),
        ({"totalAmount": "bad", "usedAmount": "3"}, None),
        ({"totalAmount": "nan", "usedAmount": "3"}, None),
        ({"totalAmount": "10", "usedAmount": "inf"}, None),
        ({"totalAmount": "-1", "usedAmount": "0"}, None),
        ({"totalAmount": "10", "usedAmount": "-1"}, None),
    ],
)
async def test_quota(data, expect):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": data}))
    ) as http:
        client = MioraClient(short_client=http)
        if expect is None:
            with pytest.raises(UpstreamProtocolViolation):
                await client.probe_quota(MioraCredential("long"))
        else:
            quota = await client.probe_quota(MioraCredential("long"))
            assert (quota.remaining, quota.total) == expect
            assert quota.probed_at


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"code": 1, "message": "not ok"}),
        httpx.Response(500),
    ],
)
async def test_rest_errors(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)) as http:
        client = MioraClient(short_client=http)
        with pytest.raises((MioraHTTPError, UpstreamProtocolViolation)):
            await client._request(MioraCredential("long"), "GET", "/test")


@pytest.mark.parametrize(
    "data", [{}, {"access_token": "new"}, [], {"access_token": "", "refresh_token": "new-refresh"}]
)
async def test_refresh_requires_complete_rotation(data):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))
    ) as http:
        client = MioraClient(short_client=http)
        with pytest.raises(UpstreamProtocolViolation):
            await client.refresh_token(MioraCredential("long", refresh_token="old-refresh"))


@pytest.mark.parametrize("status", [400, 401, 503])
async def test_refresh_terminal_and_retryable_errors(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status))
    ) as http:
        client = MioraClient(short_client=http)
        with pytest.raises(UpstreamReloginRequired if status < 500 else MioraHTTPError):
            await client.refresh_token(MioraCredential("long", refresh_token="old-refresh"))
        with pytest.raises(UpstreamReloginRequired):
            await client.refresh_token(MioraCredential("long"))


async def test_refresh_expiry_rotation_preserves_identity_and_project():
    claims = base64.urlsafe_b64encode(json.dumps({"sub": "same", "exp": 2000}).encode())
    token = "header." + claims.decode().rstrip("=") + ".signature"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json={"access_token": token, "refresh_token": "new-refresh"}
            )
        )
    ) as http:
        client = MioraClient(short_client=http)
        data = await client.refresh_token(
            MioraCredential("old", "old-refresh", "same", 100, "project")
        )
        assert data["expires_at"] == 2000
        assert data["project_id"] == "project"
        assert data["uid"] == "same"
        assert data["refresh_token"] == "new-refresh"


@pytest.mark.parametrize("failures,status", [([401], None), ([403], 403), ([401, 401], 401)])
async def test_short_token_reconnect_once(acp, failures, status):
    acp.failures = [AcpHTTPError(code, b"") for code in failures]
    client = MioraClient()
    cred = MioraCredential("long")
    account = client._account(cred)
    refreshed = []

    async def runtime(c, a):
        refreshed.append(True)
        return LINK["url"], "fresh"

    client._runtime = runtime
    try:
        if status is None:
            async with client._connection(cred, account, LINK["url"], "stale"):
                pass
            assert acp.entered[-1][1] == "fresh"
        else:
            with pytest.raises(AcpHTTPError) as caught:
                async with client._connection(cred, account, LINK["url"], "stale"):
                    pytest.fail("must fail")
            assert caught.value.status == status
        assert len(refreshed) == (1 if failures[0] == 401 else 0)
    finally:
        await client.aclose()


@pytest.mark.parametrize("logical_error", [False, True])
async def test_create_project_and_runtime_after_lookup_404(acp, logical_error):
    requests = []

    def handle(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/workflow/list"):
            data = {"list": [None, {"title": "other"}, {"title": mod.PROJECT_TITLE, "id": ""}]}
        elif path.endswith("/workflow/create"):
            data = "new-project"
        elif "/by-project/" in path:
            if logical_error:
                return httpx.Response(
                    200,
                    json={
                        "code": 10005,
                        "failed": True,
                        "data": None,
                        "message": "Not Found",
                        "httpStatus": 404,
                    },
                )
            return httpx.Response(404)
        elif path.endswith("/cloud-agent/runtimes"):
            assert json.loads(request.content)["projectId"] == "new-project"
            data = {"id": "new-runtime", "links": {"acpLink": LINK}}
        else:
            pytest.fail(f"Unexpected request {path}")
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        account = client._account(MioraCredential("long"))
        result = await client._runtime(MioraCredential("long"), account)
        assert result == (LINK["url"], LINK["token"])
        assert account.project_id == "new-project"
        assert account.runtime_id == "new-runtime"


@pytest.mark.parametrize("which", ["project", "runtime", "session", "lookup-error"])
async def test_required_control_identifiers(acp, which):
    def handle(request):
        path = request.url.path
        if which == "lookup-error":
            return httpx.Response(503)
        if path.endswith("/workflow/list"):
            data = {"list": []}
        elif path.endswith("/workflow/create"):
            data = "" if which == "project" else "project"
        elif "/by-project/" in path:
            data = {}
        elif path.endswith("/cloud-agent/runtimes"):
            data = {"links": {"acpLink": LINK}}
        else:
            data = {}
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        cred = MioraCredential("long", project_id="p" if which != "project" else "")
        account = client._account(cred)
        with pytest.raises((MioraHTTPError, UpstreamProtocolViolation)):
            if which == "session":
                await client._session(cred, account)
            else:
                await client._runtime(cred, account)


@pytest.mark.parametrize(
    "loaded",
    [
        None,
        {},
        {"models": {}},
        {"models": {"_meta": {}}},
        {"models": {"_meta": {"codebuddy.ai": {"availableModels": []}}}},
        {"models": {"_meta": {"codebuddy.ai": {"availableModels": [None, {}]}}}},
    ],
)
def test_invalid_catalog(loaded):
    with pytest.raises(UpstreamProtocolViolation):
        catalog_models(loaded, None)


def test_catalog_metadata_and_alias_validation():
    loaded = json.loads(json.dumps(RAW))
    items = loaded["models"]["_meta"]["codebuddy.ai"]["availableModels"]
    items.extend(
        [None, {}, items[0], {"id": "extra", "maxInputTokens": False, "maxOutputTokens": -1}]
    )
    tiers = TIERS + [
        None,
        {"category": "tier", "modelId": "unknown", "tierKey": "missing"},
        {"category": "tier", "modelId": "hy4flash-free", "tierKey": ""},
        {
            "category": "tier",
            "modelId": "extra",
            "tierKey": "extra",
            "billingFactor": -1,
            "locales": {"zh-CN": {}},
        },
    ]
    models, selections = catalog_models(loaded, tiers)
    assert len(models) == 5
    assert models[0].supports_images is True
    assert models[-1].supports_images is False
    assert models[0].max_input_tokens == 100
    assert models[-1].name == "extra"
    assert selections["miora-pro"] == ("primary-model", "pro")
    assert catalog_models(RAW, None)[0][0].credit_rate is None
    assert mod._positive_int(None) is None
    for rate in (True, None, float("nan"), -1):
        assert mod._rate(rate) is None
    assert mod._rate(0) == 0


def test_public_catalog_keeps_supported_routes_and_raw_ids():
    from src.api.model_merge import _build_aliases, _merge_provider, _sort_key, _visible

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/public-catalog.json").read_text(encoding="utf-8")
    )
    models, selections = catalog_models(fixture["loaded"], fixture["tiers"])
    assert len(models) == 34
    patterns = ("custom_model_*", "*sub*agent*", "summary", "browser_use_*", "file_search_agent")
    grouped = {}
    _merge_provider(
        grouped, "miora", _visible({model.id.lower(): model for model in models}, patterns)
    )
    entries = sorted(grouped.values(), key=_sort_key)
    aliases = _build_aliases(entries)
    assert len(entries) == 34
    assert len({entry["id"] for entry in entries}) == 34
    assert aliases["miora"]["hy4flash"] == "hy4flash"
    assert aliases["miora"]["hy4flash-free"] == "hy4flash-free"
    assert selections["hy4flash"][0] == "hy4flash"
    assert selections["hy4flash-free"][0] == "hy4flash-free"
    assert all(aliases["miora"][model.id.lower()] == model.id for model in models)


@pytest.mark.parametrize("logical,header", [
    (False, True), (True, True), (False, False), (True, False)])
async def test_429_preserves_account_retry_hints(logical, header, monkeypatch):
    monkeypatch.setattr("src.provider.base.time.time", lambda: 1000)
    body = {"code": 10005, "httpStatus": 429,
            "message": "usage reset at 1970-01-01 00:17:10 UTC+0"}
    def handle(request):
        return httpx.Response(200 if logical else 429, json=body,
                              headers={"Retry-After": "20"} if header else {})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        with pytest.raises(MioraHTTPError) as caught:
            await client._request(MioraCredential("synthetic"), "GET", "/test")
        assert caught.value.kind() == ErrKind.SOFT
        assert caught.value.retry_after_seconds == (20 if header else 30)
        assert caught.value.retry_at == (1020 if header else 1030)


async def test_token_refresh_429_preserves_hint_without_rotating_credentials(monkeypatch):
    monkeypatch.setattr("src.provider.base.time.time", lambda: 1000)
    def handle(request):
        return httpx.Response(429, headers={"Retry-After": "35"}, content=b"rate limited")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        credential = MioraCredential("synthetic", "synthetic-refresh")
        with pytest.raises(MioraHTTPError) as caught:
            await client.refresh_token(credential)
        assert caught.value.kind() == ErrKind.SOFT
        assert caught.value.retry_at == 1035 and caught.value.retry_after_seconds == 35
        assert credential.access_token == "synthetic"
        assert credential.refresh_token == "synthetic-refresh"


@pytest.mark.parametrize(
    "hint,expected",
    [
        (None, 400),
        (True, 400),
        ("404", 400),
        (200, 400),
        (399, 400),
        (400, 400),
        (404, 404),
        (500, 500),
        (599, 599),
        (600, 400),
    ],
)
async def test_logical_rest_errors_preserve_valid_http_status(hint, expected):
    def handle(request):
        return httpx.Response(
            200,
            json={
                "code": 10005,
                "failed": True,
                "data": None,
                "message": "Not Found",
                "httpStatus": hint,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        with pytest.raises(MioraHTTPError) as error:
            await client._request(MioraCredential("synthetic-token"), "GET", "/test")
        assert error.value.status == expected


@pytest.mark.parametrize("data", [[], {}, {"list": None}])
async def test_bad_project_listing_does_not_create_project(data):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        cred = MioraCredential("long")
        with pytest.raises(UpstreamProtocolViolation, match="项目列表"):
            await client._project(cred, client._account(cred))
    assert len(calls) == 1 and calls[0].method == "GET"


@pytest.mark.parametrize("mode", ["lookup", "create", "runtime", "session"])
async def test_malformed_control_object(mode, acp):
    def handle(request):
        if mode == "create" and "/by-project/" in request.url.path:
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(200, json={"data": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http)
        cred = MioraCredential("long", project_id="project")
        account = client._account(cred)
        if mode == "runtime":
            account.runtime_id = "runtime"
        with pytest.raises(UpstreamProtocolViolation):
            if mode == "session":
                await client._session(cred, account)
            else:
                await client._runtime(cred, account)


@pytest.mark.parametrize("locales", [None, {"zh-CN": None}])
def test_catalog_bad_locale_falls_back(locales):
    tiers = [
        {
            "category": "tier",
            "modelId": "primary-model",
            "tierKey": "pro",
            "locales": locales,
            "billingFactor": 1,
        }
    ]
    assert catalog_models(RAW, tiers)[0][-1].name == "pro"


@pytest.mark.parametrize(
    "frame,expected",
    [
        ({}, False),
        ({"method": "session/update", "params": None}, False),
        (update("tool_call"), True),
        (update("agent_message_chunk", "x"), False),
        (update("tool_call", meta={"codebuddy.ai": {"mode": "history"}}), False),
        ({"method": "session/update", "params": {"update": None}}, False),
    ],
)
def test_cloud_tool_is_not_client_tool(frame, expected):
    assert (native_tool_update(frame) is not None) is expected


def test_retired_chat_model_and_its_tier_are_not_returned():
    loaded = json.loads(json.dumps(RAW))
    raw = loaded["models"]["_meta"]["codebuddy.ai"]["availableModels"]
    raw.extend([{"id": "gpt-6-sol"}, {"id": "gpt-6.1-sol"}])
    models, selections = catalog_models(loaded, [*TIERS,
        {"category": "tier", "tierKey": "old-chat", "modelId": "gpt-6-sol"}])
    ids = {m.id for m in models}
    assert "gpt-6.1-sol" in ids and "gpt-6.1-sol" in selections
    assert not {"gpt-6-sol", "miora-old-chat"} & (ids | selections.keys())


@pytest.mark.parametrize("terminal", [[], [{"result": {}}], [{"error": "private detail"}],
                                       [{"result": {"stopReason": "cancelled"}}]])
async def test_bad_terminal_fails_once_and_preserves_usage(acp, api, terminal):
    _, transport = api
    usage = update("usage_update")
    usage["params"]["update"]["usage"] = {"inputTokens": 13, "outputTokens": 2}
    acp.frames = [update("agent_message_chunk", "partial"), usage, *terminal]
    seen = []
    account = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            with pytest.raises(UpstreamTurnFailure) as caught:
                async for event in client.stream_chat(account, {"messages": []}, "hy4flash-free"):
                    seen.append(event)
            assert caught.value.error_code == "upstream_incomplete_response"
            assert "private detail" not in caught.value.public_message
            assert [e.kind for e in seen] == [EventKind.CONTENT, EventKind.USAGE]
            assert seen[-1].usage.input_tokens == 13
            assert [method for method, _ in acp.calls].count("session/prompt") == 1
            assert [method for method, _ in acp.calls].count("session/cancel") == 1
            assert not client._account(account).lock.locked()
        finally:
            await client.aclose()


@pytest.mark.parametrize(("model", "frames", "expected"), [
    (
        "primary-model",
        [{"error": {"code": -32603, "message": "internal"}}],
        True,
    ),
    (
        "primary-model",
        [
            {"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "session", "update": {
                    "sessionUpdate": "usage_update",
                    "usage": {"inputTokens": 0, "outputTokens": 0, "cachedReadTokens": 0},
                }}},
            {"result": {"stopReason": "refusal"}},
        ],
        True,
    ),
    (
        "hy4flash-free",
        [{"result": {"stopReason": "refusal"}}],
        False,
    ),
    (
        "primary-model",
        [update("agent_message_chunk", "partial"), {"result": {"stopReason": "refusal"}}],
        False,
    ),
    (
        "primary-model",
        [
            {"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "session", "update": {
                    "sessionUpdate": "usage_update",
                    "usage": {"inputTokens": 12, "outputTokens": 0},
                }}},
            {"result": {"stopReason": "refusal"}},
        ],
        False,
    ),
    (
        "primary-model",
        [{"result": {"stopReason": "cancelled"}}],
        False,
    ),
])
async def test_zero_progress_paid_turn_failure_marks_credit_exhaustion_candidate(
    acp, api, model, frames, expected,
):
    _, transport = api
    acp.frames = frames
    account = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            with pytest.raises(UpstreamIncompleteResponse) as caught:
                async for _ in client.stream_chat(account, {"messages": []}, model):
                    pass
            assert caught.value.may_be_credit_exhausted is expected
        finally:
            await client.aclose()


@pytest.mark.parametrize(("model", "progressed", "expected"), [
    ("primary-model", False, True),
    ("primary-model", True, False),
    ("hy4flash-free", False, False),
])
async def test_acp_end_turn_refusal_respects_paid_and_progress_guards(
    acp, api, monkeypatch, model, progressed, expected,
):
    _, transport = api

    async def refusal_frames(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": RAW if method == "session/load" else {}}
            return
        if progressed:
            yield update("agent_thought_chunk", "thinking")
        raise UpstreamIncompleteResponse("Miora ACP 对话未成功结束", may_be_credit_exhausted=True)

    monkeypatch.setattr(FakeAcp, "rpc_frames", refusal_frames)
    account = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            with pytest.raises(UpstreamIncompleteResponse) as caught:
                async for _ in client.stream_chat(account, {"messages": []}, model):
                    pass
            assert caught.value.may_be_credit_exhausted is expected
            assert (client._account(account).runtime_id == "") is (not progressed)
        finally:
            await client.aclose()


async def test_fetch_models_clears_stale_catalog_session_on_protocol_error(acp, api, monkeypatch):
    _, transport = api
    account_cred = MioraCredential("fixture", uid="account")
    calls = 0

    async def init_once_bad(_conn, session_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise UpstreamProtocolViolation("Miora ACP 控制请求失败")
        return RAW

    monkeypatch.setattr(MioraClient, "_initialize", staticmethod(init_once_bad))
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            with pytest.raises(UpstreamProtocolViolation):
                await client.fetch_models(account_cred)
            assert client._account(account_cred).catalog_session_id == ""
            models = await client.fetch_models(account_cred)
            assert models and client._account(account_cred).catalog_session_id != ""
        finally:
            await client.aclose()


async def test_vision_prompt_streams_on_vision_model_and_rejects_text_only_model(acp, api):
    _, transport = api
    acp.frames = [update("agent_message_chunk", "Blue"), {"result": {"stopReason": "end_turn"}}]
    payload = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "Color?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AQID"}},
            ],
        }],
    }
    account = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            events = [
                event async for event in client.stream_chat(account, payload, "hy4flash-free")
            ]
            assert events[0].content == "Blue"
            sent_prompt = next(p["prompt"] for m, p in acp.calls if m == "session/prompt")
            assert sent_prompt[0] == {"type": "image", "data": "AQID", "mimeType": "image/png"}

            with pytest.raises(MioraCapabilityError, match="不支持图片输入"):
                _ = [event async for event in client.stream_chat(account, payload, "primary-model")]
        finally:
            await client.aclose()


async def test_acp_text_rate_limit_notice_raises_retryable_429_before_progress(acp, api):
    _, transport = api
    acp.frames = [
        update("agent_message_chunk", "489 rate limit exceeded (request id)"),
        {"result": {"stopReason": "refusal"}},
    ]
    cred = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        try:
            with pytest.raises(MioraHTTPError) as caught:
                _ = [
                    event
                    async for event in client.stream_chat(cred, {"messages": []}, "primary-model")
                ]
            assert caught.value.status == 429
            assert caught.value.kind() == ErrKind.SOFT

            # Once real output has progressed, ordinary text mentioning 489 stays content.
            acp.frames = [
                update("agent_message_chunk", "Answer prefix: "),
                update("agent_message_chunk", "489 rate limit exceeded is an example"),
                {"result": {"stopReason": "end_turn"}},
            ]
            events = [
                event async for event in client.stream_chat(cred, {"messages": []}, "primary-model")
            ]
            assert "".join(e.content or "" for e in events) == (
                "Answer prefix: 489 rate limit exceeded is an example"
            )

            # Empty stream upstream error before tokens raises retryable 502 SOFT for rotation.
            acp.frames = [
                update(
                    "agent_message_chunk",
                    "Empty stream: upstream ended the turn with finish_reason=error "
                    "before emitting any model token (chunks=1, bytes=1526, elapsed=24000ms)",
                ),
                {"result": {"stopReason": "refusal"}},
            ]
            with pytest.raises(MioraHTTPError) as empty_caught:
                _ = [
                    e async for e in client.stream_chat(cred, {"messages": []}, "primary-model")
                ]
            assert empty_caught.value.status == 502
            assert empty_caught.value.kind() == ErrKind.SOFT

            # Trailing 489 notice after a valid buffered tool JSON does not corrupt the JSON.
            tool_payload = {
                "messages": [{"role": "user", "content": "run"}],
                "tools": [{"type": "function", "function": {"name": "ping", "parameters": {}}}],
            }
            acp.frames = [
                update(
                    "agent_message_chunk",
                    '{"content":null,"tool_calls":[{"name":"ping","arguments":{}}]}',
                ),
                update("agent_message_chunk", "489 rate limit exceeded (req)"),
                {"result": {"stopReason": "end_turn"}},
            ]
            tool_events = [
                e async for e in client.stream_chat(cred, tool_payload, "primary-model")
            ]
            assert any(e.kind == EventKind.TOOL_CALLS for e in tool_events)
        finally:
            await client.aclose()


@pytest.mark.parametrize("stale_mode", ["404", "no_link", "503"])
async def test_hibernated_runtime_wakes_new_runtime_and_pre_prompt_error_clears_runtime(
    acp, api, monkeypatch, stale_mode,
):
    def handle(request):
        path = request.url.path
        if "/cloud-agent/runtimes/stale" in path:
            if stale_mode == "404":
                return httpx.Response(404)
            if stale_mode == "503":
                return httpx.Response(503)
            return httpx.Response(200, json={"data": {"id": "stale", "links": {}}})
        if path.endswith("/cloud-agent/runtimes") and request.method == "POST":
            return httpx.Response(
                200, json={"data": {"id": "woken-rt", "links": {"acpLink": LINK}}}
            )
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        cred = MioraCredential("long", project_id="project")
        acc = client._account(cred)
        acc.runtime_id = "stale"
        acc.catalog_session_id = "old-session"
        if stale_mode == "503":
            with pytest.raises(MioraHTTPError):
                await client._runtime(cred, acc)
        else:
            res = await client._runtime(cred, acc)
            assert res == (LINK["url"], LINK["token"])
            assert acc.runtime_id == "woken-rt"
            assert acc.catalog_session_id == ""

    # Pre-prompt ACP protocol failure in stream_chat also clears cached runtime_id.
    _, api_transport = api

    async def fail_set_model(self, method, params):
        if method == "session/set_model":
            raise UpstreamProtocolViolation("Miora ACP 控制请求失败")
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", fail_set_model)
    cred2 = MioraCredential("fixture", uid="account")
    async with httpx.AsyncClient(transport=api_transport) as http2:
        client2 = MioraClient(short_client=http2, stream_client=http2)
        try:
            acc2 = client2._account(cred2)
            acc2.models, acc2.selections = catalog_models(RAW, TIERS)
            with pytest.raises(UpstreamProtocolViolation):
                _ = [e async for e in client2.stream_chat(cred2, {"messages": []}, "hy4flash-free")]
            assert acc2.runtime_id == ""
        finally:
            await client2.aclose()




LIFECYCLE_BODY = (
    b"FailedOperation.RequestInProgress: "
    b"sandbox lifecycle or instance update is in progress (409)"
)


@pytest.mark.parametrize("status", [400, 409, 500, 502])
@pytest.mark.parametrize("recover", [True, False])
@pytest.mark.parametrize("path", [
    "/api/ai/cloud-agent/runtimes/runtime",
    "/api/ai/cloud-agent/runtimes",
    "/api/ai/cloud-agent/runtimes/runtime/update-effort",
    "/api/ai/cloud-agent/sessions",
])
async def test_lifecycle_preparation_retry_is_bounded(monkeypatch, status, recover, path):
    calls, delays = [], []

    def handle(request):
        calls.append(request)
        if recover and len(calls) == 3:
            return httpx.Response(200, json={"code": 0, "data": {"ok": True}})
        return httpx.Response(status, content=LIFECYCLE_BODY)

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        credential = MioraCredential("long", uid="account")
        if recover:
            assert await client._request(credential, "POST", path) == {"ok": True}
        else:
            with pytest.raises(mod.MioraLifecycleBusy) as caught:
                await client._request(credential, "POST", path)
            assert caught.value.status == 502
            assert caught.value.kind() == ErrKind.SOFT
            assert caught.value.body == LIFECYCLE_BODY
        assert len(calls) == 3 and delays == [0.5, 1.0]
        await client.aclose()


@pytest.mark.parametrize("path,body", [
    ("/api/ai/cloud-agent/sessions", b"ordinary conflict"),
    ("/api/ai/cloud-agent/sessions", b"FailedOperation.RequestInProgress: unrelated operation"),
    ("/api/auth/refresh-token", LIFECYCLE_BODY),
])
async def test_unrelated_errors_are_not_retried(path, body):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(409, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(MioraHTTPError) as caught:
            await client._request(MioraCredential("long"), "POST", path)
        assert type(caught.value) is MioraHTTPError
        assert len(calls) == 1
        await client.aclose()


@pytest.mark.parametrize("stage", ["runtime", "session", "update-effort", "update-subagent-models"])
async def test_busy_preparation_preserves_runtime_without_prompt(acp, api, monkeypatch, stage):
    _requests, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        credential = MioraCredential("long", uid="account")
        await client.fetch_models(credential)
        account = client._account(credential)
        original = client._request

        async def request(cred, method, path, **kwargs):
            if (stage == "runtime" and path.endswith("/runtimes/runtime")) or (
                stage == "session" and path.endswith("/sessions")
            ) or path.endswith("/" + stage):
                raise mod.MioraLifecycleBusy(502, LIFECYCLE_BODY)
            return await original(cred, method, path, **kwargs)

        monkeypatch.setattr(client, "_request", request)
        with pytest.raises(mod.MioraLifecycleBusy):
            _ = [event async for event in client._stream_session_once(
                credential, account, {}, [], ("hy4flash-free", "tier"))]
        assert account.runtime_id == "runtime"
        assert account.catalog_session_id == "session"
        assert not any(method == "session/prompt" for method, _ in acp.calls)
        await client.aclose()


async def test_lifecycle_business_error_http_200_is_retried(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={
                "code": 1, "httpStatus": 409, "message": LIFECYCLE_BODY.decode()})
        return httpx.Response(200, json={"code": 0, "data": {"sessionId": "session"}})

    async def sleep(delay):
        assert delay == 0.5

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        account = mod._Account(project_id="project", runtime_id="runtime")
        assert await client._session(MioraCredential("long"), account) == "session"
        assert len(calls) == 2 and account.runtime_id == "runtime"
        await client.aclose()


async def test_locked_stream_fetches_empty_catalog_without_reacquiring_identity(acp, api):
    _requests, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        credential = MioraCredential("long", uid="locked-catalog-user")
        account = client._account(credential)
        assert not account.models
        async with client._account_turn(account):
            events = [event async for event in client.stream_chat_locked(
                credential, {"messages": []}, "primary-model", account,
            )]
        assert account.models
        assert [event.kind for event in events] == [EventKind.CONTENT, EventKind.FINISH]
        assert events[0].content == "answer"
        assert not account.lock.locked()
