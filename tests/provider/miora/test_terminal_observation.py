"""Transport attribution and opt-in, read-only diagnostics for a final refusal."""
import asyncio
import json
import logging
import time

import httpx
import pytest

from src.provider.base import UpstreamIncompleteResponse
from src.provider.miora import diagnostics
from src.provider.miora.acp import AcpConnection


@pytest.fixture
def selected(monkeypatch, caplog):
    monkeypatch.setattr(diagnostics, "get_api_key_id", lambda: "target")
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "target")
    monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", str(int(time.time()) + 120))
    caplog.set_level(logging.INFO, logger=diagnostics.__name__)


def test_window(selected, monkeypatch):
    assert diagnostics.enabled()
    for key in ("*", "another", ""):
        monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", key)
        assert not diagnostics.enabled()
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "target")
    for expiry in ("", "invalid", "0", str(int(time.time()) + 90000)):
        monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", expiry)
        assert not diagnostics.enabled()
    monkeypatch.delenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH")
    assert not diagnostics.enabled()


def _event(**frame):
    return ("data: " + json.dumps({"jsonrpc": "2.0", **frame}) + "\n\n").encode()


@pytest.mark.parametrize("source", ["get", "post"])
@pytest.mark.parametrize("outcome", ["error", "success", "missing", "off"])
async def test_final_refusal(selected, monkeypatch, caplog, source, outcome):
    if outcome == "off":
        monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "another")
    started = asyncio.Event()
    requests = []

    class Feed(httpx.AsyncByteStream):
        def __init__(self, channel):
            self.channel = channel

        async def __aiter__(self):
            await started.wait()
            if self.channel == source:
                yield _event(method="session/endTurn", params={
                    "sessionId": "PRIVATE", "stopReason": "refusal"}, source="spoof")
                yield _event(id=4, error={"code": 9999})
                yield _event(id=1, method="session/request_permission")
                yield _event(id=True, error={"code": 9998})
                yield _event(method="session/update", params={"text": "PRIVATE"})
                if outcome == "error":
                    yield _event(id=1, error={"code": -32602, "type": "invalid_params",
                                              "message": "PRIVATE", "data": "PRIVATE"})
                if outcome == "success":
                    yield _event(id=1, result={"stopReason": "end_turn", "text": "PRIVATE"})
            await asyncio.Event().wait()

    async def handle(request):
        requests.append(request.method)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "POST":
            started.set()
        return httpx.Response(200, headers={"Acp-Connection-Id": "PRIVATE",
                                            "Content-Type": "text/event-stream"},
                              stream=Feed(request.method.lower()))

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http,
                AcpConnection(http, "https://example.test", "PRIVATE") as conn):
        with pytest.raises(UpstreamIncompleteResponse) as exc:
            async with asyncio.timeout(2):
                async for _ in conn.rpc_frames("session/prompt", {"sessionId": "PRIVATE"}):
                    pytest.fail("No output after refusal")
        assert exc.value.error_code == "upstream_refusal"
        assert conn.prompt_terminal_source == source + "_end_turn"
        assert not conn.prompt_callback_seen
    assert requests == ["GET", "POST", "DELETE"]
    logs = [r.getMessage() for r in caplog.records if r.name == diagnostics.__name__]
    assert not any(s in caplog.text for s in ("PRIVATE", "spoof", "9999", "9998"))
    if outcome == "off":
        assert len(logs) == 1 and "event=end_turn" in logs[0]
    else:
        assert len(logs) == 2 and "source=" + source in logs[0]
        if outcome == "missing":
            assert "late_rpc_missing" in logs[1]
        else:
            assert "event=late_rpc_reply" in logs[1] and "source=" + source in logs[1]
            assert ("code=-32602 type=invalid_params" if outcome == "error"
                    else "result=True error=False stop=end_turn") in logs[1]


async def test_expired_read_budget(selected, caplog):
    async with httpx.AsyncClient() as http:
        conn = AcpConnection(http, "https://example.test", "unused")
        await conn._observe_late_reply(1, 0)
    assert "late_rpc_missing" in caplog.text


async def test_refusal_observation_is_forced_when_diagnostics_are_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(diagnostics, "enabled", lambda: False)

    def observe(event, payload, **kwargs):
        calls.append((event, kwargs))

    monkeypatch.setattr(diagnostics, "acp_observe", observe)
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, "https://example.test", "private")

        async def post(request):
            await connection._queue.put({"method": "session/endTurn", "params": {
                "sessionId": "s", "stopReason": "refusal"}})
            await connection._queue.put({"id": request["id"], "result": {
                "stopReason": "refusal"}})

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamIncompleteResponse):
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]
    assert [(event, kwargs["force"]) for event, kwargs in calls] == [
        ("end_turn", True), ("late_rpc_reply", True),
    ]


async def test_refusal_rpc_reply_is_forced_when_diagnostics_are_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(diagnostics, "enabled", lambda: False)

    def observe(event, payload, **kwargs):
        calls.append((event, kwargs))

    monkeypatch.setattr(diagnostics, "acp_observe", observe)
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, "https://example.test", "private")

        async def post(request):
            await connection._queue.put({"id": request["id"], "result": {
                "stopReason": "refusal"}})
            await connection._queue.put({"method": "session/endTurn", "params": {
                "sessionId": "s", "stopReason": "refusal"}})

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamIncompleteResponse):
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]
    assert calls[0][0] == "rpc_reply" and calls[0][1]["force"] is True
