"""Wire-level Miora client-tool handoff and cloud-tool deny regressions (offline)."""

import asyncio
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from src.auth.session import create_session_token
from src.config import Settings
from src.main import build_app
from src.provider.miora import MioraProvider
from src.provider.miora.client import PROJECT_TITLE, MioraClient
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes
from tests.helpers.constants import SECRET
from tests.helpers.startup import wait_for_startup
from tests.provider.miora.test_acp import QueueStream, packet
from tests.provider.miora.test_client import LINK, RAW, TIERS, update

BLOCKED = "Miora requested cloud tool execution; the gateway blocked it"
PROGRESS = "synthetic follow-up progress"
RESULT = "SYNTHETIC CLIENT TOOL RESULT"
TOOL = "fixture_lookup"
MODEL = "hy4flash-free@miora"


class MockMiora:
    def __init__(self):
        self.prompts = []
        self.methods = []
        self.denials = []
        self.denial_failure = None
        self.permission_burst = 0
        self.burst_end = "native"
        self.burst_seen = {}
        self.cancel_failure = False
        self.streams = {}
        self.closed = 0
        self.next_turn = "initial"
        self.plain_answer = "Hello"
        self.local_answer = None
        self.recovery_reply = None
        self.recovery_request_id = None

    async def handle(self, request):
        if str(request.url) != LINK["url"]:
            return self.rest(request)
        if request.method == "GET":
            cid = str(len(self.streams) + self.closed + 1)
            stream = self.streams[cid] = QueueStream()
            return httpx.Response(200, headers={"Acp-Connection-Id": cid}, stream=stream)
        cid = request.headers["Acp-Connection-Id"]
        if request.method == "DELETE":
            assert self.streams.pop(cid).closed
            self.burst_seen.pop(cid, None)
            self.closed += 1
            return httpx.Response(204)
        frame = json.loads(request.content)
        method = frame.get("method")
        self.methods.append(method)
        stream = self.streams[cid]
        if method is None:
            self.denials.append(frame)
            if self.next_turn == "native-handoff":
                failed = update("tool_call_update")
                failed["params"]["update"].update(toolCallId="native-fixture", status="failed")
                await stream.queue.put(packet(failed))
                await stream.queue.put(packet(update("agent_message_chunk", self.recovery_reply)))
                await stream.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                    "params": {"sessionId": "session", "stopReason": "end_turn"}}))
                await stream.queue.put(packet({"jsonrpc": "2.0", "id": self.recovery_request_id,
                                              "result": {"stopReason": "end_turn"}}))
                return httpx.Response(202)
            if self.denial_failure == "http429":
                return httpx.Response(429, text="private mock response")
            if self.denial_failure == "disconnect":
                raise httpx.ReadError("private mock connection error", request=request)
            if self.denial_failure == "timeout":
                await asyncio.Future()
            if self.denial_failure in ("rpc-json", "rpc-sse"):
                # A 200 transport response can still explicitly reject the denial reply.
                await stream.queue.put(packet(update("tool_call")))
                rpc_error = {"jsonrpc": "2.0", "id": frame["id"], "error": {
                    "code": -32603, "message": "private mock denial rejection"}}
                if self.denial_failure == "rpc-sse":
                    return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                          content=packet(rpc_error))
                return httpx.Response(200, json=rpc_error)
            if cid in self.burst_seen:
                seen = self.burst_seen[cid] + 1
                self.burst_seen[cid] = seen
                if seen < self.permission_burst:
                    await stream.queue.put(packet(self.permission(seen)))
                    return httpx.Response(202)
                if self.burst_end == "eof":
                    await stream.queue.put(None)
                    return httpx.Response(202)
                if self.burst_end == "quiet":
                    return httpx.Response(202)
            # Model a native-tool notification only after the mock receives the rejection.
            await stream.queue.put(packet(update("tool_call")))
            return httpx.Response(202)
        if method == "session/cancel":
            if self.cancel_failure:
                raise httpx.ReadError("private mock cancel error", request=request)
            return httpx.Response(202)
        if method != "session/prompt":
            result = RAW if method == "session/load" else {}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": frame["id"], "result": result})
        prompt = frame["params"]["prompt"][0]["text"]
        self.prompts.append(prompt)
        if self.next_turn == "refusal":
            await stream.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                "params": {"sessionId": "session", "stopReason": "refusal"}}))
            return httpx.Response(202)
        if self.next_turn == "native-handoff":
            self.recovery_request_id = frame["id"]
            # A proposal generated before the denial is a discarded draft.
            await stream.queue.put(packet(update("agent_message_chunk", "discarded draft")))
            pending = update("tool_call")
            pending["params"]["update"].update(toolCallId="native-fixture", status="pending")
            await stream.queue.put(packet(pending))
            permission = self.permission(0)
            permission["params"]["toolCall"] = {"toolCallId": "native-fixture"}
            await stream.queue.put(packet(permission))
            return httpx.Response(202)
        if self.next_turn == "plain":
            text = self.plain_answer
        elif self.next_turn == "initial":
            text = json.dumps({"content": None, "tool_calls": [{"name": TOOL, "arguments": {}}]})
        elif self.next_turn in ("local-file", "local-file-with-metadata"):
            call = {"type": "function", "function": {
                "name": "read", "arguments": json.dumps({"path": "fixture.txt"})}}
            if self.next_turn == "local-file-with-metadata":
                call.update(id="upstream-fixture-id", index=7)
            text = json.dumps({"content": None, "tool_calls": [call]})
        elif self.next_turn == "cloud-only":
            await stream.queue.put(packet(self.permission(0)))
            return httpx.Response(202)
        elif self.next_turn == "local-file-result":
            assert self.local_answer and self.local_answer in prompt
            text = json.dumps({"content": self.local_answer, "tool_calls": []})
        elif self.next_turn in ("malformed", "malformed-progress"):
            assert RESULT in prompt
            if self.next_turn == "malformed-progress":
                await stream.queue.put(packet(update("agent_thought_chunk", PROGRESS)))
            usage = update("usage_update")
            usage["params"]["update"]["usage"] = {"inputTokens": 12, "outputTokens": 0}
            await stream.queue.put(packet(usage))
            text = '{"content":null,"tool_calls":[{"name":"not_declared","arguments":{}}]}'
        elif self.next_turn == "success":
            text = json.dumps({"content": "fixture complete", "tool_calls": []})
        else:
            assert RESULT in prompt
            if self.next_turn == "progress":
                await stream.queue.put(packet(update("agent_thought_chunk", PROGRESS)))
            # History is not a live cloud request and must not interrupt the turn.
            history = update("tool_call", meta={"codebuddy.ai": {"mode": "history"}})
            await stream.queue.put(packet(history))
            await stream.queue.put(packet(update("usage_update") | {"params": {
                "sessionId": "session", "update": {"sessionUpdate": "usage_update",
                    "usage": {"inputTokens": 12, "outputTokens": 0}}}}))
            # A buffered client proposal must not be emitted if the same turn later fails.
            await stream.queue.put(packet(update("agent_message_chunk", json.dumps({
                "content": None, "tool_calls": [{"name": TOOL, "arguments": {}}]}))))
            if self.permission_burst:
                self.burst_seen[cid] = 0
                await stream.queue.put(packet(self.permission(0)))
                return httpx.Response(202)
            await stream.queue.put(packet({"jsonrpc": "2.0", "id": "mock-permission",
                "method": "session/request_permission", "params": {"sessionId": "session"}}))
            return httpx.Response(202)
        await stream.queue.put(packet(update("agent_message_chunk", text)))
        await stream.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
            "params": {"sessionId": "session", "stopReason": "end_turn"}}))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": frame["id"],
                                        "result": {"stopReason": "end_turn"}})

    @staticmethod
    def permission(index):
        return {"jsonrpc": "2.0", "id": f"mock-permission-{index}",
                "method": "session/request_permission", "params": {"sessionId": "session"}}

    @staticmethod
    def rest(request):
        assert request.url.host == "miora.design", request.url
        path = request.url.path
        if path.endswith("/tiers"):
            data = TIERS
        elif path.endswith("/workflow/list"):
            data = {"list": [{"title": PROJECT_TITLE, "id": "project"}]}
        elif "/runtimes/by-project/" in path:
            data = {"runtimeId": "runtime"}
        elif path.endswith("/runtimes/runtime"):
            data = {"links": {"acpLink": LINK}}
        elif path.endswith("/sessions"):
            data = {"sessionId": "session"}
        elif path.endswith("/credit"):
            data = {"totalAmount": 100, "usedAmount": 0}
        else:
            data = {}
        return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture()
def wire_app(tmp_path, monkeypatch):
    async def assert_mock_runtime(host):
        assert host == "test.sandbox.cloudstudio.club"

    monkeypatch.setattr("src.provider.miora.client.ensure_public_host", assert_mock_runtime)
    wire = MockMiora()
    transport = httpx.AsyncClient(transport=httpx.MockTransport(wire.handle))
    provider = MioraProvider(client=MioraClient(short_client=transport, stream_client=transport))
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root", MIORA_CHAT_MIN_INTERVAL=0,
                        MIORA_MAX_REQUESTS_PER_WINDOW=0, MEDIA_ENABLED=False)
    app = build_app(settings, providers={"miora": provider})
    with TestClient(app) as client:
        wait_for_startup(app, client)
        client.cookies.set("coding2api_session", create_session_token("root", SECRET))
        yield app, client, wire


def test_chat_history_after_refusal_and_scoped_diagnostics(wire_app, monkeypatch):
    app, client, wire = wire_app
    import_account(client)
    wait_for_probes(app, client)
    key = app.state.api_keys.create("root", "comparison", provider_binding="miora")
    import time

    monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", str(int(time.time()) + 600))
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", key["id"])
    headers = {"Authorization": "Bearer " + key["api_key"]}
    path = "/v1/chat/completions"
    first = {"role": "user", "content": "Hi"}
    reply = {"role": "assistant", "content": "Hello", "reasoning_content": "样例"}
    repeat = {"role": "user", "content": "fixture-private"}
    body = {"model": MODEL, "max_tokens": 8192, "max_completion_tokens": None,
            "messages": [first]}
    wire.next_turn = "plain"
    initial = client.post(path, json=body, headers=headers)
    assert initial.status_code == 200
    assert "within 8192 tokens" in wire.prompts[0]
    wire.next_turn = "refusal"
    failed = client.post(path, json=body | {"stream": True, "max_tokens": 128000,
        "messages": [first, reply, repeat, repeat]}, headers=headers)
    assert failed.status_code == 400
    assert failed.json()["error"]["code"] == "upstream_refusal"
    assert len(wire.prompts) == 2
    assert wire.prompts[-1].count("fixture-private") == 2
    assert wire.prompts[-1].count("样例") == 1
    wire.next_turn = "plain"
    follow = body | {"messages": [first, reply, {"role": "user", "content": "Say hello"}]}
    assert client.post(path, json=follow, headers=headers).status_code == 200
    assert len(wire.prompts) == 3 and "fixture-private" not in wire.prompts[-1]
    other = client.post(path, json=body, headers=api_headers(app))
    assert other.status_code == 200
    assert app.state.services.log_repo.flush()

    def comparison(response):
        logs = client.get("/api/logs", params={"request_id": response.headers["x-request-id"]})
        return [row["message"] for row in logs.json()["lines"]
                if row["message"].startswith("Miora comparison:")]

    assert not comparison(other)
    messages = comparison(failed)
    assert len(messages) == 2
    assert any(f"stage=ingress bytes={len(failed.request.content)} " in s for s in messages)
    assert any(f"stage=acp_text bytes={len(wire.prompts[1].encode())} " in s for s in messages)
    for message in messages:
        assert "legacy=128000 completion=null camel=absent budget=128000" in message
        assert "repeated_users=1 history_count=1 history=1:str/2/6" in message
        assert "fixture-private" not in message and "样例" not in message


def conversation(anthropic):
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    tools = ([{"name": TOOL, "input_schema": schema}] if anthropic else
             [{"type": "function", "function": {"name": TOOL, "parameters": schema}}])
    return {"model": MODEL, "max_tokens": 64, "tools": tools,
            "messages": [{"role": "user", "content": "Use the fixture function."}]}


def tool_result(body, answer, anthropic):
    if anthropic:
        call = answer["content"][0]
        assert call["type"] == "tool_use" and call["name"] == TOOL and call["input"] == {}
        body["messages"] += [{"role": "assistant", "content": [call]}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call["id"], "content": RESULT}]}]
    else:
        message = answer["choices"][0]["message"]
        call = message["tool_calls"][0]
        assert call["function"]["name"] == TOOL and json.loads(call["function"]["arguments"]) == {}
        body["messages"] += [{"role": "assistant", "tool_calls": [call]},
                              {"role": "tool", "tool_call_id": call["id"], "content": RESULT}]


@pytest.mark.parametrize("anthropic", [False, True], ids=["openai", "anthropic"])
@pytest.mark.parametrize(("turn", "stream", "status"), [
    ("success", False, 200), ("blocked", False, 422), ("blocked", True, 422),
    ("progress", True, 200),
])
def test_client_tool_followup_with_native_cloud_attempt(wire_app, anthropic, turn, stream, status):
    app, client, wire = wire_app
    for name in ("fixture-account-a", "fixture-account-b"):
        import_account(client, uid=name)
    wait_for_probes(app, client)
    path = "/v1/messages" if anthropic else "/v1/chat/completions"
    headers = api_headers(app)
    body = conversation(anthropic)
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text
    tool_result(body, first.json(), anthropic)
    wire.next_turn = turn
    response = client.post(path, headers=headers, json=body | {"stream": stream})
    assert response.status_code == status, response.text
    assert len(wire.prompts) == 2 and RESULT in wire.prompts[-1]
    assert not wire.streams
    if turn == "success":
        assert "fixture complete" in response.text and not wire.denials
        assert wire.methods.count("session/cancel") == 0
        return
    assert wire.denials == [{"jsonrpc": "2.0", "id": "mock-permission",
                            "result": {"outcome": {"outcome": "cancelled"}}}]
    assert wire.methods.count("session/cancel") == 1
    assert response.text.count(BLOCKED) == 1
    assert TOOL not in response.text and "mock-permission" not in response.text
    assert app.state.services.log_repo.flush()
    logs = client.get("/api/logs", params={"request_id": response.headers["x-request-id"]})
    assert logs.status_code == 200
    messages = [row["message"] for row in logs.json()["lines"]
                if row["logger"] == "src.provider.miora.client"]
    assert [message for message in messages if message.startswith("Miora ACP turn blocked:")] == [
        "Miora ACP turn blocked: upstream_tool_blocked "
        "(client_functions=True reason=invalid_tool_id pending=0)"]
    # New shape/timing logs must coexist with exactly one policy denial, without payload data.
    assert all(message.startswith((
        "Miora ACP turn blocked:", "Miora request shape:", "Miora preparation stage:",
        "Miora prompt submitted:", "Miora terminal shape:", "Miora delivery stages:",
    )) for message in messages)
    assert [message for message in messages if message.startswith("Miora request shape:")] == [
        "Miora request shape: model=hy4flash-free actual_model=hy4flash-free "
        "effort=default effort_present=False effort_type=null tools_count=1 "
        "tool_choice=absent tool_choice_type=null parallel_present=False "
        "parallel_explicit_true=False system_count=0 developer_count=0 user_count=1 "
        "assistant_count=1 tool_count=1"]
    terminal = [message for message in messages if message.startswith("Miora terminal shape:")]
    delivery = [message for message in messages if message.startswith("Miora delivery stages:")]
    assert len(terminal) == len(delivery) == 1
    number = r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
    progressed = turn == "progress"
    assert re.fullmatch(
        "Miora terminal shape: source=unknown stop_reason=missing callback_seen=True "
        rf"callback_count=1 denial_ack_count=0 output_emitted={progressed} "
        rf"prompt_elapsed_ms={number}", terminal[0])
    first_event = number if progressed else "None"
    assert re.fullmatch(
        "Miora delivery stages: turn_attempts=1 extra_turn_attempts=0 "
        rf"first_effective_event_ms={first_event} first_content_ms=None last_content_ms=None "
        rf"elapsed_ms={number} content_seen=False reasoning_seen={progressed} tool_seen=False",
        delivery[0])
    for message in messages:
        if message.startswith("Miora preparation stage:"):
            assert re.fullmatch(
                "Miora preparation stage: stage=(identity_wait|catalog|runtime|tier|effort|"
                rf"session|acp_setup) elapsed_ms={number}(?: attempt=[01])?", message)
    safe_logs = "\n".join(messages)
    for sensitive in (RESULT, PROGRESS, TOOL, "Use the fixture function.", "mock-permission",
                      "fixture-account-a", "fixture-account-b", "sessionId", "access_token",
                      "signature", "fixture.txt"):
        assert sensitive not in safe_logs
    if status == 422:
        assert response.json()["error"]["code"] == "upstream_tool_blocked"
    else:
        assert response.headers["content-type"].startswith("text/event-stream")
        assert PROGRESS in response.text
        if anthropic:
            assert response.text.count("event: error") == 1
            assert "event: message_stop" not in response.text
        else:
            assert '"code": "upstream_tool_blocked"' in response.text
            assert response.text.count("data: [DONE]") == 1
    candidates = app.state.credentials.candidates(["miora"])
    assert len(candidates) == 2
    assert all(not c.disabled and c.err_count == 0 and not c.cooling_until
               and not c.model_cooldowns for c in candidates)
    app.state.stats_collector.flush()
    recorded = client.get("/api/stats/events", params={"provider": "miora", "ok": 0}).json()
    assert len(recorded["events"]) == 1
    assert recorded["events"][0]["error_type"] == "upstream_tool_blocked"
    assert recorded["events"][0]["input_tokens"] == 12
    assert recorded["events"][0]["output_tokens"] == 0
