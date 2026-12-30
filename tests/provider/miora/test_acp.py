from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from src.engine.executor import _TimedReader
from src.provider.base import ErrKind, UpstreamIncompleteResponse, UpstreamProtocolViolation
from src.provider.miora.acp import AcpConnection, AcpHTTPError, _PromptPostEOF, jsonrpc_frames

URL = "https://unit.sandbox.cloudstudio.club/acp"


def packet(frame):
    return f"data: {json.dumps(frame)}\n\n".encode()


class QueueStream(httpx.AsyncByteStream):
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closed = False

    async def __aiter__(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("status,kind", [(401, ErrKind.SOFT), (402, ErrKind.CREDIT)])
def test_short_ticket_classification(status, kind):
    assert AcpHTTPError(status, b"").kind() == kind


@pytest.mark.parametrize("method,header", [
    ("GET", True), ("POST", True), ("GET", False), ("POST", False)])
async def test_acp_429_keeps_account_retry_hints(method, header, monkeypatch):
    monkeypatch.setattr("src.provider.base.time.time", lambda: 1000)
    async def handle(request):
        return httpx.Response(429, json={"message": "usage reset at 1970-01-01 00:17:10 UTC+0"},
                              headers={"Retry-After": "20"} if header else {})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        connection = AcpConnection(http, URL, "synthetic")
        if method == "GET":
            with pytest.raises(AcpHTTPError) as caught:
                await connection.__aenter__()
            error = caught.value
        else:
            await connection._post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            error = await connection._queue.get()
        assert error.kind() == ErrKind.SOFT
        assert error.retry_after_seconds == (20 if header else 30)
        assert error.retry_at == (1020 if header else 1030)


async def test_frame_control_json_and_event_filter():
    response = httpx.Response(200, content=(
        b'event: heartbeat\ndata: invalid\n\n'
        b'data: {"connected":true}\n\ndata: []\n\n'
        b'data: {"jsonrpc":"","method":"_codebuddy.ai/loadHeartbeat"}\n\n'
        + packet({"jsonrpc": "2.0", "id": 1, "result": {}})))
    assert [frame async for frame in jsonrpc_frames(response)] == [
        {"jsonrpc": "2.0", "id": 1, "result": {}}]


@pytest.mark.parametrize("raw", [b"data: bad\n\n", b'data: {"jsonrpc":"1.0"}\n\n'])
async def test_invalid_frames(raw):
    with pytest.raises(UpstreamProtocolViolation):
        _ = [frame async for frame in jsonrpc_frames(httpx.Response(200, content=raw))]


async def test_double_stream_call_prompt_and_unknown_method():
    incoming = QueueStream()
    requests = []

    async def handle(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "connection"},
                                  stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        frame = json.loads(request.content)
        assert request.headers["Acp-Connection-Id"] == "connection"
        if "method" not in frame:
            assert frame["result"]["outcome"]["outcome"] == "cancelled"
            return httpx.Response(202)
        if frame["method"] == "initialize":
            await incoming.queue.put(packet({"jsonrpc": "2.0", "id": "server-id",
                                             "method": "session/request_permission"}))
            await incoming.queue.put(packet({"jsonrpc": "2.0", "id": frame["id"],
                                             "result": {"protocolVersion": 1}}))
            return httpx.Response(202)
        if frame["method"] == "session/cancel":
            return httpx.Response(202)
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/update",
                                         "params": {"value": "tail"}}))
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": None}))
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "other"}}))
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "session"}}))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=
            packet({"jsonrpc": "2.0", "id": frame["id"], "result": {"stopReason": "end_turn"}}))

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        assert await connection.call("initialize", {}) == {"protocolVersion": 1}
        frames = [x async for x in connection.rpc_frames(
            "session/prompt", {"sessionId": "session"})]
        assert frames[-1]["result"]["stopReason"] == "end_turn"
        assert frames[0]["params"]["value"] == "tail"
        await connection.notify("session/cancel", {"sessionId": "session"})
    assert requests[-1].method == "DELETE"
    assert requests[0].headers["Authorization"] == "Bearer private"


@pytest.mark.parametrize("status,headers", [(401, {}), (200, {})])
async def test_enter_failure_closes_stream(status, headers):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(status, headers=headers))) as client:
        with pytest.raises((AcpHTTPError, UpstreamProtocolViolation)):
            async with AcpConnection(client, URL, "private"):
                pytest.fail("connection should not enter")


async def test_exit_unentered_and_delete_network_error():
    incoming = QueueStream()

    def handle(request):
        if request.method == "DELETE":
            raise httpx.ConnectError("offline")
        return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connection = AcpConnection(client, URL, "private")
        await connection.__aexit__(None, None, None)
        async with connection:
            pass


@pytest.mark.parametrize("response", [
    httpx.Response(500, content=b"upstream error"),
    httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"invalid"),
    httpx.Response(200, headers={"Content-Type": "application/json"}, json=[]),
    httpx.Response(200, headers={"Content-Type": "application/json"}, json={"jsonrpc": "1.0"}),
    httpx.Response(200, content=b"unrecognized"),
])
async def test_post_errors_are_propagated(response):
    incoming = QueueStream()

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        return response

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        with pytest.raises((AcpHTTPError, UpstreamProtocolViolation)):
            await connection.call("initialize", {})


@pytest.mark.parametrize("raw", [b"", b"data: broken\n\n"])
async def test_get_stream_failure(raw):
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, content=raw)
        return httpx.Response(202)

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        with pytest.raises(UpstreamProtocolViolation):
            await connection.call("initialize", {})


async def test_timeout(caplog):
    incoming = QueueStream()

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        return httpx.Response(202)

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private", timeout=.01) as connection):
        with pytest.raises(UpstreamProtocolViolation, match="超时"):
            await connection.call("initialize", {})
    assert "Miora ACP RPC timed out: method=initialize elapsed=" in caplog.text


async def test_prompt_deadline_survives_timed_reader_task_switch():
    incoming = QueueStream()
    progress = {"jsonrpc": "2.0", "method": "session/update", "params": {}}
    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "POST":
            await incoming.queue.put(packet(progress))
        return httpx.Response(202)

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private", timeout=.05) as connection):
        reader = _TimedReader(connection.rpc_frames("session/prompt", {"sessionId": "s"}))
        try:
            assert await reader.next(.5) == progress
            with pytest.raises(UpstreamProtocolViolation, match="请求超时"):
                await reader.next(.5)
        finally:
            await reader.aclose()
    assert incoming.closed


async def test_json_result_and_rpc_error():
    incoming = QueueStream()
    calls = 0

    def handle(request):
        nonlocal calls
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        calls += 1
        field = "result" if calls == 1 else "error"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": calls, field: {}})

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        assert await connection.call("initialize", {}) == {}
        with pytest.raises(UpstreamProtocolViolation, match="控制请求失败"):
            await connection.call("initialize", {})


async def test_call_missing_result(monkeypatch):
    async def empty_frames(self, method, params):
        for frame in [{"notification": True}]:
            yield frame

    monkeypatch.setattr(AcpConnection, "rpc_frames", empty_frames)
    connection = AcpConnection(httpx.AsyncClient(), URL, "private")
    try:
        with pytest.raises(UpstreamProtocolViolation, match="缺少结果"):
            await connection.call("initialize", {})
    finally:
        await connection.client.aclose()


@pytest.mark.parametrize("post_last", [False, True])
@pytest.mark.parametrize("reason", ["end_turn", "stop", "max_tokens", "length"])
async def test_post_sse_eof_recovers_only_after_complete_get_end_turn(post_last, reason):
    incoming = QueueStream()
    end_read = asyncio.Event()

    class PostStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if post_last:
                await end_read.wait()
            yield b": POST stream ended without a result\n\n"

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "complete answer"}}}}))
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "s", "stopReason": reason}}))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              stream=PostStream())

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private", timeout=.2) as connection):
        # 旧请求残留的内部 EOF 标识不能完成当前请求。
        await connection._queue.put(_PromptPostEOF(999))
        frames = []
        async for frame in connection.rpc_frames("session/prompt", {"sessionId": "s"}):
            frames.append(frame)
            if frame.get("method") == "session/endTurn":
                end_read.set()
        assert frames[0]["params"]["update"]["content"]["text"] == "complete answer"
        assert frames[-1] == {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": reason}}


@pytest.mark.parametrize("mode", ["failed", "missing", "wrong_session", "post_error", "get_error"])
async def test_post_eof_does_not_hide_failed_missing_or_rpc_error_end_turn(mode, monkeypatch):
    incoming = QueueStream()
    get_error_published = asyncio.Event()

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        if mode != "missing":
            await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                "params": {"sessionId": "other" if mode == "wrong_session" else "s",
                           "stopReason": "error" if mode == "failed" else "end_turn"}}))
        error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": "failed"}}
        if mode == "get_error":
            await incoming.queue.put(packet(error))
            # Make the terminal error available before POST advertises EOF.
            await get_error_published.wait()
        body = packet(error) if mode == "post_error" else b": EOF\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    timeout = .03 if mode in ("missing", "wrong_session") else 5
    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private", timeout=timeout) as connection):
        publish = connection._publish

        async def publish_with_barrier(frame):
            await publish(frame)
            if "error" in frame:
                get_error_published.set()

        if mode == "get_error":
            monkeypatch.setattr(connection, "_publish", publish_with_barrier)
        if mode in ("get_error", "post_error"):
            frames = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]
            assert "error" in frames[-1]
            assert not any("result" in frame for frame in frames)
        else:
            with pytest.raises(UpstreamProtocolViolation):
                _ = [frame async for frame in connection.rpc_frames(
                    "session/prompt", {"sessionId": "s"})]


async def test_failed_get_end_turn_after_post_eof_is_rejected_without_timer_race(monkeypatch):
    """精确控制两条通道的完成顺序，不能靠超时碰巧证明失败 endTurn 被拒绝。"""
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "private")

        async def post(request):
            connection._queue.put_nowait({"jsonrpc": "2.0", "method": "session/endTurn",
                "params": {"sessionId": "s", "stopReason": "error"}})
            connection._queue.put_nowait(_PromptPostEOF(request["id"]))

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamProtocolViolation, match="未成功结束"):
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]


@pytest.mark.parametrize("reason", ["error", "cancelled", "canceled"])
@pytest.mark.parametrize("result_first", [False, True])
async def test_failed_get_end_turn_cannot_be_hidden_by_successful_post_result(
    monkeypatch, reason, result_first
):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")
        terminal = {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}
        end = {"jsonrpc": "2.0", "method": "session/endTurn",
               "params": {"sessionId": "s", "stopReason": reason}}

        async def post(_request):
            connection._queue.put_nowait({"jsonrpc": "2.0", "method": "session/update",
                                         "params": {"value": "partial answer"}})
            for frame in ([terminal, end] if result_first else [end, terminal]):
                connection._queue.put_nowait(frame)

        monkeypatch.setattr(connection, "_post", post)
        seen = []
        with pytest.raises(UpstreamProtocolViolation, match="未成功结束"):
            async for frame in connection.rpc_frames("session/prompt", {"sessionId": "s"}):
                seen.append(frame)
        assert seen[0]["params"]["value"] == "partial answer"
        assert not any("result" in frame for frame in seen)
        assert connection._active_method == ""


async def test_post_eof_needs_an_explicit_success_reason_in_get_end_turn(monkeypatch):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")

        async def post(request):
            connection._queue.put_nowait({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "s"}})
            connection._queue.put_nowait(_PromptPostEOF(request["id"]))

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamProtocolViolation, match="未成功结束"):
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]


async def test_post_eof_and_colliding_server_request_does_not_count_as_rpc_result():
    incoming = QueueStream()
    replies = []

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(request.content)
        if "method" not in body:
            replies.append(body)
            return httpx.Response(202)
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "s", "stopReason": "end_turn"}}))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=packet({
            "jsonrpc": "2.0", "id": 1, "method": "fs/read_text_file",
            "params": {"path": "private-fixture.txt"}}))

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        frames = [frame async for frame in connection.rpc_frames(
            "session/prompt", {"sessionId": "s"})]
        assert frames[-1]["result"] == {"stopReason": "end_turn"}
    assert replies == [{"jsonrpc": "2.0", "id": 1,
                        "error": {"code": -32601, "message": "Method not found"}}]


async def test_sse_notification_response_does_not_mark_a_prompt_eof():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=packet({
                "jsonrpc": "2.0", "id": None, "result": {}})))) as client:
        connection = AcpConnection(client, URL, "private")
        await connection.notify("session/cancel", {"sessionId": "s"})
        # 通知ACK不属于对话结果，也不能塞住没有消费者的队列。
        assert connection._queue.empty()


async def test_connection_timeout_bounds_wait_for_get_response_headers():
    blocker = asyncio.Event()
    cancelled = asyncio.Event()

    async def handle(request):
        try:
            await blocker.wait()
        finally:
            cancelled.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(UpstreamProtocolViolation, match="建链超时"):
            await AcpConnection(client, URL, "private", timeout=.01).__aenter__()
    assert cancelled.is_set()


async def test_connection_timeout_also_closes_stalled_error_response_body():
    incoming = QueueStream()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(401, stream=incoming))) as client:
        with pytest.raises(UpstreamProtocolViolation, match="建链超时"):
            await AcpConnection(client, URL, "private", timeout=.01).__aenter__()
    assert incoming.closed


async def test_cancellation_notification_cannot_hold_connection_forever():
    incoming = QueueStream()
    blocker = asyncio.Event()
    cancelled = asyncio.Event()

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        try:
            await blocker.wait()
        finally:
            cancelled.set()

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private", timeout=.01) as connection):
        await connection.notify("session/cancel", {"sessionId": "s"})
    assert cancelled.is_set()


@pytest.mark.parametrize(
    "error_type", [httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout])
@pytest.mark.parametrize("terminal", [None, "result", "error"])
async def test_prompt_post_transport_interruption_preserves_rpc_terminal_or_get_completion(
        error_type, terminal):
    incoming = QueueStream()

    class InterruptedPost(httpx.AsyncByteStream):
        async def __aiter__(self):
            if terminal is not None:
                value = {"stopReason": "end_turn"} if terminal == "result" else {"code": -32001}
                yield packet({"jsonrpc": "2.0", "id": 1, terminal: value})
            raise error_type("POST response interrupted")

    async def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        await incoming.queue.put(packet({"jsonrpc": "2.0", "method": "session/endTurn",
                                         "params": {"sessionId": "s", "stopReason": "end_turn"}}))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              stream=InterruptedPost())

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        frames = [frame async for frame in connection.rpc_frames(
            "session/prompt", {"sessionId": "s"})]
        if terminal == "error":
            assert "error" in frames[-1]
            assert not any("result" in frame for frame in frames)
        else:
            assert frames[-1]["result"] == {"stopReason": "end_turn"}


async def test_control_post_transport_interruption_is_not_recovered_as_prompt():
    incoming = QueueStream()

    class InterruptedControl(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": no result\n\n"
            raise httpx.ReadError("control failed")

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, headers={"Acp-Connection-Id": "c"}, stream=incoming)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              stream=InterruptedControl())

    async with (httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client,
                AcpConnection(client, URL, "private") as connection):
        with pytest.raises(httpx.ReadError):
            await connection.call("initialize", {})


def _long_update(kind, *, session_id="s", text="progress", meta=None):
    return {"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session_id, "_meta": meta, "update": {
            "sessionUpdate": kind, "content": {"type": "text", "text": text}}}}


@pytest.mark.parametrize("frame,expected", [
    (_long_update("agent_message_chunk"), True),
    (_long_update("agent_thought_chunk"), True),
    (_long_update("agent_message_chunk", session_id="other"), False),
    (_long_update("agent_message_chunk", text=""), False),
    (_long_update("agent_message_chunk", meta={"codebuddy.ai": {"mode": "history"}}), False),
    (_long_update("usage_update"), False),
    ({"method": "session/update", "params": None}, False),
    ({"method": "gateway/ping"}, False),
])
def test_only_live_model_output_for_this_session_counts_as_progress(frame, expected):
    assert AcpConnection._prompt_progress(frame, "s") is expected


@pytest.mark.parametrize("method,expected_count", [("session/prompt", 5), ("initialize", 2)])
async def test_only_prompt_progress_extends_reading_past_original_deadline(
        monkeypatch, method, expected_count):
    # Control the monotonic clock used by rpc_frames, not the event loop's actual timer.
    actual_loop = asyncio.get_running_loop()
    moment = actual_loop.time()
    class Clock:
        def time(self):
            return moment

    # Supply the fake clock only to the provider module; asyncio timeout/task internals
    # retain the real event loop, so this test does not wait for production-sized deadlines.
    from types import SimpleNamespace

    import src.provider.miora.acp as acp

    monkeypatch.setattr(acp, "asyncio", SimpleNamespace(
        get_running_loop=Clock, create_task=asyncio.create_task, timeout_at=asyncio.timeout_at,
        CancelledError=asyncio.CancelledError, Queue=asyncio.Queue))
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, URL, "synthetic", timeout=300)
        async def post(_request):
            pass

        monkeypatch.setattr(connection, "_post", post)
        frames = connection.rpc_frames(method, {"sessionId": "s"})
        good = _long_update("agent_message_chunk")
        seen = []
        try:
            for advance in (0, 250, 250, 250, 200, 251):
                # The first pull starts the RPC clock; subsequent pulls simulate elapsed time.
                if seen:
                    moment += advance
                connection._queue.put_nowait(good)
                try:
                    seen.append(await anext(frames))
                except UpstreamProtocolViolation as error:
                    assert "请求超时" in str(error)
                    break
        finally:
            await frames.aclose()
        assert len(seen) == expected_count
        # Prompt reaches 950s with progress, then hits the 1200s total cap at 1201s.
        # Control reaches only 250s; queued model updates cannot extend its deadline.
        assert connection._queue.qsize() == 1
        assert connection._active_method == ""


async def test_queued_nonprogress_never_resets_prompt_idle_deadline(monkeypatch):
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, URL, "synthetic", timeout=.025)
        async def post(_request):
            pass

        monkeypatch.setattr(connection, "_post", post)
        frames = connection.rpc_frames("session/prompt", {"sessionId": "s"})
        noise = _long_update("agent_thought_chunk", session_id="other")
        connection._queue.put_nowait(noise)
        assert await anext(frames) == noise
        await asyncio.sleep(.05)
        connection._queue.put_nowait(_long_update("agent_message_chunk"))
        with pytest.raises(UpstreamProtocolViolation, match="请求超时"):
            await anext(frames)
        assert connection._queue.qsize() == 1


@pytest.mark.parametrize("stale", [{"result": {"stopReason": "end_turn"}}, {"error": {}}])
async def test_late_rpc_result_or_error_is_not_delivered_to_current_prompt(monkeypatch, stale):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic", timeout=.25)
        frame = {"method": "session/endTurn", "params": {"sessionId": "s"}}

        async def post(request):
            await connection._queue.put({"id": request["id"] - 1, **stale})
            await connection._queue.put(frame)
            await connection._queue.put({"id": request["id"], "result": {"stopReason": "length"}})

        monkeypatch.setattr(connection, "_post", post)
        frames = [item async for item in connection.rpc_frames(
            "session/prompt", {"sessionId": "s"})]
        assert frames == [frame, {"id": 1, "result": {"stopReason": "length"}}]


@pytest.mark.parametrize("result_first", [True, False])
@pytest.mark.parametrize("result,reason,expected", [
    ({}, "end_turn", {"stopReason": "end_turn"}),
    ({}, "length", {"stopReason": "length"}),
    ({}, None, {}),
    ({"stopReason": "refusal"}, "end_turn", {"stopReason": "refusal"}),
])
async def test_prompt_ack_uses_only_explicit_successful_end_turn(
    monkeypatch, result_first, result, reason, expected,
):
    async with httpx.AsyncClient() as http:
        connection = AcpConnection(http, URL, "synthetic")

        async def post(request):
            terminal = {"id": request["id"], "result": result}
            end = {"method": "session/endTurn", "params": {"sessionId": "s", "stopReason": reason}}
            connection._queue.put_nowait(_long_update("agent_message_chunk"))
            for frame in ([terminal, end] if result_first else [end, terminal]):
                connection._queue.put_nowait(frame)

        monkeypatch.setattr(connection, "_post", post)
        frames = [frame async for frame in connection.rpc_frames(
            "session/prompt", {"sessionId": "s"})]
    assert frames[0] == _long_update("agent_message_chunk")
    assert frames[-1] == {"id": 1, "result": expected}


async def test_rejected_callback_is_last_frame_after_successful_post_eof(monkeypatch):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic", timeout=.25)
        denied = []

        async def post(request):
            await connection._queue.put({"method": "session/endTurn", "params": {
                "sessionId": "s", "stopReason": "end_turn"}})
            await connection._queue.put(_PromptPostEOF(request["id"]))
            await connection._queue.put({
                "id": "permission", "method": "session/request_permission"})

        async def reject(frame):
            denied.append(frame["id"])

        monkeypatch.setattr(connection, "_post", post)
        monkeypatch.setattr(connection, "_reject_request", reject)
        frames = [item async for item in connection.rpc_frames(
            "session/prompt", {"sessionId": "s"})]
        assert denied == ["permission"]
        assert frames[-1]["result"] == {"stopReason": "end_turn"}


@pytest.mark.parametrize("outcome", ["success", "transport", "unexpected"])
async def test_prompt_after_multiple_denials_preserves_success_or_classifies_failure(
        monkeypatch, outcome):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic", timeout=2)
        denied = []
        terminal = {"id": 1, "result": {"stopReason": "end_turn"}}
        get_end = {"method": "session/endTurn", "params": {"sessionId": "s",
                                  "stopReason": "end_turn"}}
        error = (httpx.ReadError("sensitive upstream detail") if outcome == "transport"
                 else RuntimeError("unexpected local failure"))

        async def post(_request):
            for index in range(9):
                await connection._queue.put({"id": f"fixture-{index}",
                                             "method": "session/request_permission"})
            if outcome == "success":
                await connection._queue.put(get_end)
                await connection._queue.put(terminal)
            else:
                await connection._queue.put(error)

        async def reject(frame):
            denied.append(frame["id"])

        async def collect():
            return [item async for item in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]

        monkeypatch.setattr(connection, "_post", post)
        monkeypatch.setattr(connection, "_reject_request", reject)
        if outcome == "success":
            assert await collect() == [get_end, terminal]
        elif outcome == "transport":
            with pytest.raises(UpstreamIncompleteResponse, match="after denying") as caught:
                await collect()
            assert "sensitive" not in caught.value.public_message
        else:
            with pytest.raises(RuntimeError, match="unexpected local failure") as caught:
                await collect()
            assert caught.value is error
        assert denied == [f"fixture-{i}" for i in range(9)]
        assert connection._active_method == "" and connection._queue.empty()


async def test_control_rpc_error_synchronously_cancels_its_post_producer(monkeypatch):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")
        finished = asyncio.Event()

        async def post(request):
            try:
                await connection._queue.put({"id": request["id"], "error": {}})
                await asyncio.Future()
            finally:
                finished.set()

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamProtocolViolation, match="控制请求失败"):
            await connection.call("initialize", {})
        assert finished.is_set()
        assert connection._active_method == ""


@pytest.mark.parametrize(("fault", "label"), [
    ({"code": -32001, "message": "sensitive-upstream-detail"}, "-32001"),
    ({"code": "sensitive-upstream-detail", "data": "sensitive-upstream-detail"}, "None"),
    ({"code": True}, "None"),
    ({"code": 2**31}, "None"),
    ("sensitive-upstream-detail", "None"),
])
async def test_rpc_failure_logs_only_sanitized_diagnostic_fields(monkeypatch, caplog, fault, label):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")

        async def post(request):
            connection._queue.put_nowait({"id": request["id"], "error": fault})

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamProtocolViolation, match="控制请求失败"):
            await connection.call("session/load", {})
    assert f"Miora ACP RPC failed: method=session/load code={label}" in caplog.text
    assert "sensitive-upstream-detail" not in caplog.text


async def test_unknown_terminal_reason_is_not_written_to_logs(monkeypatch, caplog):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")

        async def post(_request):
            connection._queue.put_nowait({"method": "session/endTurn", "params": {
                "sessionId": "s", "stopReason": "sensitive-upstream-detail",
            }})

        monkeypatch.setattr(connection, "_post", post)
        with pytest.raises(UpstreamProtocolViolation, match="未成功结束"):
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]
    assert "Miora ACP turn failed: stop_reason=unknown" in caplog.text
    assert "sensitive-upstream-detail" not in caplog.text


@pytest.mark.parametrize(("reason", "with_callback", "expected"), [
    ("refusal", False, True),
    ("refusal", True, False),
    ("error", False, False),
    ("cancelled", False, False),
])
async def test_refusal_before_callbacks_marks_credit_exhaustion_candidate(
    monkeypatch, reason, with_callback, expected,
):
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")

        async def post(_request):
            if with_callback:
                await connection._queue.put({"id": "cb", "method": "session/request_permission"})
            await connection._queue.put({"method": "session/endTurn", "params": {
                "sessionId": "s", "stopReason": reason,
            }})

        async def reject(_frame):
            return None

        monkeypatch.setattr(connection, "_post", post)
        monkeypatch.setattr(connection, "_reject_request", reject)
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            _ = [frame async for frame in connection.rpc_frames(
                "session/prompt", {"sessionId": "s"})]
    assert caught.value.may_be_credit_exhausted is expected
    assert caught.value.retryable_before_output is expected


async def test_control_rpc_grace_allows_fast_post_202_and_cancels_slow_post(monkeypatch):
    import src.provider.miora.acp as acp

    monkeypatch.setattr(acp, "POST_CLOSE_GRACE_SECONDS", 0.05)

    # 1. Fast POST finishes naturally within grace -> not cancelled.
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")
        cancelled_fast = False
        completed_fast = False

        async def fast_post(request):
            nonlocal cancelled_fast, completed_fast
            connection._queue.put_nowait({"id": request["id"], "result": {"ok": True}})
            try:
                await asyncio.sleep(0.01)
                completed_fast = True
            except asyncio.CancelledError:  # pragma: no cover - 本用例在宽限内自然完成
                cancelled_fast = True
                raise

        monkeypatch.setattr(connection, "_post", fast_post)
        assert await connection.call("initialize", {}) == {"ok": True}
        assert completed_fast is True
        assert cancelled_fast is False

    # 2. Slow POST exceeds grace -> cleanly cancelled after grace expires.
    async with httpx.AsyncClient() as client:
        connection = AcpConnection(client, URL, "synthetic")
        cancelled_slow = False

        async def slow_post(request):
            nonlocal cancelled_slow
            connection._queue.put_nowait({"id": request["id"], "result": {"ok": True}})
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_slow = True
                raise

        monkeypatch.setattr(connection, "_post", slow_post)
        assert await connection.call("session/load", {}) == {"ok": True}
        assert cancelled_slow is True


async def test_post_double_cancellation_does_not_leak_httpcore_connection():
    from src.provider.lazy_clients import _pool_stats

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(4096)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            await writer.drain()
            msg = b'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'
            writer.write(f"{len(msg):x}\r\n".encode() + msg + b"\r\n")
            await writer.drain()
            await asyncio.sleep(5)
        except Exception:  # pragma: no cover - 客户端关闭后的传输断开
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/acp"
    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=16),
        timeout=httpx.Timeout(10.0, read=None),
    ) as rpc_client:
        connection = AcpConnection(rpc_client, url, "tok", post_client=rpc_client)
        post_task = asyncio.create_task(
            connection._post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        )
        await connection._queue.get()
        post_task.cancel()
        await asyncio.sleep(0)
        post_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await post_task
        stats = _pool_stats(rpc_client)
        assert stats is not None
        _total, active, _idle, _closed, queued = stats
        assert active == 0
        assert queued == 0
    server.close()


async def test_finish_shielded_and_aenter_aexit_complete_cleanup_under_asyncio_cancel():
    from contextlib import asynccontextmanager

    from src.provider.miora.acp import _finish_shielded

    # 1. _finish_shielded completes cleanup even when caller receives asyncio.CancelledError.
    finished = False
    started = asyncio.Event()

    async def slow_cleanup():
        nonlocal finished
        started.set()
        await asyncio.sleep(0.03)
        finished = True

    task = asyncio.create_task(_finish_shielded(slow_cleanup()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished is True

    # 2. __aenter__ cancelled before response assignment still closes underlying stream gen.
    gen_closed = False

    class _CancelBeforeYieldClient:
        @asynccontextmanager
        async def stream(self, *_a, **_kw):
            nonlocal gen_closed
            try:
                await asyncio.sleep(10)
                yield None  # pragma: no cover - cancelled before yielding
            finally:
                gen_closed = True

    conn = AcpConnection(_CancelBeforeYieldClient(), URL, "tok")
    enter_task = asyncio.create_task(conn.__aenter__())
    await asyncio.sleep(0.01)
    enter_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await enter_task
    assert gen_closed is True

    # 3. __aenter__ with non-generator context object (no .gen attr) safely skips gen.aclose().
    class _OpaqueContext:
        async def __aenter__(self):
            raise RuntimeError("boom")

    class _OpaqueClient:
        def stream(self, *_a, **_kw):
            return _OpaqueContext()

    conn2 = AcpConnection(_OpaqueClient(), URL, "tok")
    with pytest.raises(RuntimeError, match="boom"):
        await conn2.__aenter__()


async def test_acp_diagnostics_isolate_concurrent_keys_and_ignore_stale_frames(monkeypatch, caplog):
    import logging
    import time

    from src import request_context
    from src.provider.miora import diagnostics

    monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", str(int(time.time()) + 600))
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "selected")
    caplog.set_level(logging.INFO, logger=diagnostics.__name__)
    submitted = []

    async def run(key, code):
        request_context.set_api_key_id(key)
        async with httpx.AsyncClient() as client:
            connection = AcpConnection(client, URL, "synthetic")

            async def post(request):
                submitted.append(key)
                for session, value in (("stale", 9998), ("current", code)):
                    connection._queue.put_nowait({
                        "method": "session/endTurn",
                        "params": {"sessionId": session, "stopReason": "refusal",
                                   "error": {"code": value, "message": "PRIVATE"}},
                    })

            monkeypatch.setattr(connection, "_post", post)
            with pytest.raises(UpstreamIncompleteResponse) as exc:
                _ = [frame async for frame in connection.rpc_frames(
                    "session/prompt", {"sessionId": "current"})]
            assert exc.value.stop_reason == "refusal"

    await asyncio.gather(run("selected", 4321), run("other", 9999))
    assert sorted(submitted) == ["other", "selected"]
    logs = " ".join(r.getMessage() for r in caplog.records if r.name == diagnostics.__name__)
    assert "4321" in logs and "9999" in logs and "refusal" in logs
    assert not any(value in logs for value in ("9998", "PRIVATE", "current"))
