"""Only locally acknowledged, session-matched permission denials reach the tool bridge."""

import asyncio
import json

import httpx
import pytest

from src.provider.miora.acp import AcpConnection, AcpPermissionDenied, _denied_tool_id
from tests.provider.miora.test_acp import URL, QueueStream, packet


@pytest.mark.parametrize("params,expected", [
    (None, None), ({}, None), ({"sessionId": "other"}, None),
    ({"sessionId": "s", "toolCall": None}, None),
    ({"sessionId": "s", "toolCall": {"toolCallId": None}}, None),
    ({"sessionId": "s", "toolCall": {"toolCallId": 7}}, None),
    ({"sessionId": "s", "toolCall": {"toolCallId": ""}}, None),
    ({"sessionId": "s", "toolCall": {"toolCallId": "x" * 257}}, None),
    ({"sessionId": "s", "toolCall": {"toolCallId": "fixture"}}, "fixture"),
    ({"sessionId": "s", "toolCall": {"toolCallId": "x" * 256}}, "x" * 256),
])
def test_denial_correlation_requires_a_bounded_id_from_current_session(params, expected):
    assert _denied_tool_id({"params": params}, "s") == expected


@pytest.mark.parametrize("method", ["session/prompt", "initialize"])
async def test_denial_signal_follows_ack_and_is_only_for_prompts(method):
    incoming = QueueStream()
    replied = []
    acknowledged = asyncio.Event()

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        frame = json.loads(request.content)
        if "method" not in frame:
            replied.append(frame)
            acknowledged.set()
            return httpx.Response(202)
        await incoming.queue.put(packet({"jsonrpc": "2.0", "id": "permission",
            "method": "session/request_permission", "params": {"sessionId": "s",
                "toolCall": {"toolCallId": "native-fixture"}}}))
        await asyncio.wait_for(acknowledged.wait(), 1)
        if method == "session/prompt":
            await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                "params": {"sessionId": "s", "stopReason": "end_turn"}}))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": frame["id"],
                                         "result": {"stopReason": "end_turn"}})

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http,
                AcpConnection(http, URL, "fixture") as connection):
        frames = []
        async for frame in connection.rpc_frames(method, {"sessionId": "s"}):
            if isinstance(frame, AcpPermissionDenied):
                assert replied and frame.tool_call_id == "native-fixture"
            frames.append(frame)
    assert replied == [{"jsonrpc": "2.0", "id": "permission",
                        "result": {"outcome": {"outcome": "cancelled"}}}]
    assert sum(isinstance(frame, AcpPermissionDenied) for frame in frames) == (
        1 if method == "session/prompt" else 0)


@pytest.mark.parametrize("method", ["fs/read_text_file", "fs/write_text_file", "terminal/create"])
async def test_unadvertised_client_callbacks_are_method_not_found(method):
    replies = []

    async def handle(request):
        replies.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        connection = AcpConnection(http, URL, "fixture")
        await connection._reject_request({"id": "callback", "method": method,
                                          "params": {"path": "private-fixture"}})
    assert replies == [{"jsonrpc": "2.0", "id": "callback",
                        "error": {"code": -32601, "message": "Method not found"}}]
