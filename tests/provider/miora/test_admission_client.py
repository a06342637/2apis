"""Already-owned runtime turns retain catalogue and connection preflight behavior."""

from contextlib import asynccontextmanager

import httpx
import pytest

from src.provider.base import Model
from src.provider.miora import client as module
from src.provider.miora.acp import AcpHTTPError
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential


@pytest.mark.parametrize("status,failures,calls", [(500, 1, 1), (502, 1, 2), (503, 2, 2)])
async def test_locked_catalogue_preserves_bounded_acp_connect_retry(
    monkeypatch, status, failures, calls,
):
    client = MioraClient()
    credential = MioraCredential("t", uid="u")
    account = client._account(credential)
    connection_calls = []

    async def request(*args, **kwargs):
        return {}

    async def runtime(*args):
        account.runtime_id = "runtime"
        return "https://test.sandbox.cloudstudio.club/acp", "ticket"

    async def session(*args):
        return "session"

    @asynccontextmanager
    async def connection(*args):
        connection_calls.append(True)
        if len(connection_calls) <= failures:
            raise AcpHTTPError(status, b"edge unavailable")
        yield object()

    async def initialize(*args):
        return {}

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_runtime", runtime)
    monkeypatch.setattr(client, "_session", session)
    monkeypatch.setattr(client, "_connection", connection)
    monkeypatch.setattr(client, "_initialize", initialize)
    monkeypatch.setattr(module, "catalog_models", lambda *args: ([Model(id="m")], {"m": ("m", "")}))
    await account.lock.acquire()
    try:
        if failures == calls:
            with pytest.raises(AcpHTTPError) as caught:
                await client._fetch_models_locked(credential, account)
            assert caught.value.status == status
            assert account.runtime_id == ""
        else:
            assert (await client._fetch_models_locked(credential, account))[0].id == "m"
        assert account.lock.locked() and len(connection_calls) == calls
    finally:
        account.lock.release()


@pytest.mark.parametrize("status,calls", [(500, 1), (502, 2), (503, 2)])
async def test_locked_stream_connect_retry_is_only_before_prompt_and_is_bounded(
    monkeypatch, status, calls,
):
    client = MioraClient()
    credential = MioraCredential("t", uid="u")
    account = client._account(credential)
    preparations = []

    async def prepare(*args):
        preparations.append(True)
        account.runtime_id = "runtime"
        return "https://test.sandbox.cloudstudio.club/acp", "ticket", "session"

    @asynccontextmanager
    async def connection(*args):
        raise AcpHTTPError(status, b"edge unavailable")
        # The contextmanager interface requires a yield; all callers in this test fail on entry.
        yield

    monkeypatch.setattr(client, "_prepare_turn", prepare)
    monkeypatch.setattr(client, "_connection", connection)
    with pytest.raises(AcpHTTPError) as caught:
        await anext(client._stream_session_once(credential, account, {}, [], ("m", "tier")))
    assert caught.value.status == status and len(preparations) == calls
    assert account.runtime_id == ""


async def test_explicit_long_stream_timeout_is_passed_to_acp_connection(monkeypatch):
    observed = []

    class Connection:
        def __init__(self, *args, **kwargs):
            observed.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(module, "get_stream_timeout", lambda: 900.0)
    monkeypatch.setattr(module, "AcpConnection", Connection)
    transport = httpx.MockTransport(lambda _: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(stream_client=http)
        async with client._open_connection("https://test.sandbox.cloudstudio.club/acp", "ticket"):
            assert observed[0]["timeout"] == 900.0


@pytest.mark.parametrize("locked,uid", [(False, "u"), (True, "wrong")])
async def test_locked_helper_rejects_unowned_runtime_or_wrong_identity(locked, uid):
    client = MioraClient()
    account = client._account(MioraCredential("t", uid="u"))
    if locked:
        await account.lock.acquire()
    try:
        with pytest.raises(ValueError, match="not acquired"):
            await anext(client.stream_chat_locked(MioraCredential("t", uid=uid), {}, "m", account))
    finally:
        if locked:
            account.lock.release()


@pytest.mark.parametrize("frame,is_reply", [
    ({"error": {"message": "private callback error"}}, True),
    ({"result": {}}, True),
    ({"error": {}}, False),
])
def test_callback_ack_errors_are_not_prompt_results(frame, is_reply):
    from src.provider.base import UpstreamProtocolViolation
    from src.provider.miora.acp import _check_callback_ack

    if is_reply and "error" in frame:
        with pytest.raises(UpstreamProtocolViolation, match="acknowledge") as caught:
            _check_callback_ack(frame, is_reply)
        assert "private" not in caught.value.public_message
    else:
        _check_callback_ack(frame, is_reply)


async def test_prompt_timeout_after_denial_is_terminal_incomplete_and_never_replayed(monkeypatch):
    import asyncio

    from src.provider.base import UpstreamIncompleteResponse
    from src.provider.miora.acp import AcpConnection

    posted, denied = [], []
    transport = httpx.MockTransport(lambda _: pytest.fail("test must not use network"))
    async with httpx.AsyncClient(transport=transport) as http:
        connection = AcpConnection(
            http, "https://test.sandbox.cloudstudio.club/acp", "t", timeout=1,
        )

        async def post(request):
            posted.append(request)
            await asyncio.Event().wait()

        async def reject(frame):
            denied.append(frame)
            await asyncio.sleep(0)

        frames = [{"id": "permission", "method": "session/request_permission"}]

        async def next_frame():
            if frames:
                return frames.pop()
            # Raise only after the acknowledged denial, independently of OS timer precision.
            raise TimeoutError

        monkeypatch.setattr(connection._queue, "get", next_frame)
        monkeypatch.setattr(connection, "_post", post)
        monkeypatch.setattr(connection, "_reject_request", reject)
        with pytest.raises(UpstreamIncompleteResponse, match="after denying"):
            [frame async for frame in connection.rpc_frames("session/prompt", {"sessionId": "s"})]
    assert len(posted) == len(denied) == 1
    assert connection._active_method == ""
