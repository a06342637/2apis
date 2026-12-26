"""Original-style direct SSE contract, with retained Raccoon extensions."""
from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest

from src.provider.base import EventKind
from src.provider.raccoon.client import EP_CHAT, RaccoonClient, RaccoonProvider
from src.provider.raccoon.credential import derive_device_id
from src.tasks.pacer import Pacer


def frame(delta: dict, *, finish: str | None = None) -> bytes:
    body = {"model": "sn-test", "choices": [
        {"index": 0, "delta": delta, "finish_reason": finish},
    ]}
    return ("data: " + json.dumps(body) + "\n\n").encode()


class IncrementalStream(httpx.AsyncByteStream):
    def __init__(self):
        self.finish = asyncio.Event()
        self.closed = False
        self.finished = False

    async def __aiter__(self):
        yield frame({"reasoning_content": "thinking"})
        yield frame({"content": "first token"})
        await self.finish.wait()
        self.finished = True
        yield frame({}, finish="stop")
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("effort", [None, "low", "medium", "high", "max"])
async def test_direct_sse_preserves_original_transport_and_added_effort(effort):
    upstream = IncrementalStream()
    calls = []
    payload = {
        "messages": [{"role": "developer", "content": "system"},
                     {"role": "user", "content": "test"}],
        "stream": False, "reasoning_effort": effort,
        "tools": [{"type": "function", "function": {"name": "inspect",
                  "parameters": {"type": "object", "properties": {}}}}],
        "temperature": 0.4,
    }
    original = copy.deepcopy(payload)

    def handle(request):
        calls.append(request)
        assert request.method == "POST" and request.url.path == EP_CHAT
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.headers["x-client-device-id"] == derive_device_id("u")
        body = json.loads(request.content)
        assert body["model"] == "sn-test" and body["stream"] is True
        assert body.get("reasoning_effort") == effort
        assert ("reasoning_effort" in body) is (effort is not None)
        assert body["messages"][0]["role"] == "system"
        assert body["tools"] == original["tools"]
        assert body["temperature"] == 0.4
        assert body["stream_options"] == {"include_usage": True}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=upstream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = RaccoonProvider(client=RaccoonClient(stream_client=http),
                                   pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=2))
        stream = provider.stream_chat({"uid": "u", "access_token": "test-token"},
                                      payload, "sn-test")
        try:
            async with asyncio.timeout(3):
                first = await anext(stream)
                second = await anext(stream)
                assert first.kind is EventKind.REASONING and first.content == "thinking"
                assert second.kind is EventKind.CONTENT and second.content == "first token"
                assert not upstream.finished and not upstream.finish.is_set()
                assert provider.pacer.running("u") == 1
                upstream.finish.set()
                remaining = [event async for event in stream]
            assert remaining[-1].kind is EventKind.FINISH
            assert remaining[-1].finish_reason == "stop"
            assert provider.pacer.running("u") == 0
            assert upstream.closed
            assert len(calls) == 1  # No visit, login, check-in, bind, or renewal in chat.
            assert payload == original
        finally:
            upstream.finish.set()
            await stream.aclose()


async def test_direct_sse_close_before_finish_releases_actual_reader_and_uid_slot():
    upstream = IncrementalStream()
    calls = []

    def handle(request):
        calls.append(request)
        assert request.url.path == EP_CHAT
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=upstream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = RaccoonProvider(client=RaccoonClient(stream_client=http),
                                   pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=2))
        stream = provider.stream_chat({"uid": "u", "access_token": "test-token"},
                                      {"messages": []}, "sn-test")
        try:
            async with asyncio.timeout(3):
                assert (await anext(stream)).kind is EventKind.REASONING
                assert provider.pacer.running("u") == 1
                await stream.aclose()
            assert upstream.closed and not upstream.finished
            assert provider.pacer.running("u") == 0
            assert len(calls) == 1
        finally:
            upstream.finish.set()
            await stream.aclose()
