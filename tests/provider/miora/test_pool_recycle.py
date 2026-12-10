"""Miora 连接池耗尽自愈与诊断快照测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from src.provider.lazy_clients import LazyClients, _pool_snapshot
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential


class _StubClients(LazyClients):
    def __init__(self) -> None:
        self._stream_client = None
        self._short_client = None
        self._proxy = None


class _FakeConn:
    def __init__(self, *, idle: bool = False, closed: bool = False) -> None:
        self._idle = idle
        self._closed = closed

    def is_idle(self) -> bool:
        return self._idle

    def is_closed(self) -> bool:
        return self._closed


def test_pool_snapshot_reports_counts_and_unknown() -> None:
    fake_client = SimpleNamespace(
        _transport=SimpleNamespace(
            _pool=SimpleNamespace(
                _connections=[
                    _FakeConn(idle=False, closed=False),
                    _FakeConn(idle=True, closed=False),
                    _FakeConn(idle=False, closed=True),
                ],
                _requests=[object(), object()],
            )
        )
    )
    assert _pool_snapshot(fake_client) == "connections=3 active=1 idle=1 closed=1 queued=2"  # type: ignore[arg-type]
    assert _pool_snapshot(SimpleNamespace()) == "pool=unknown"  # type: ignore[arg-type]


async def test_recycle_pooled_drops_exhausted_client_and_ignores_stale() -> None:
    holder = _StubClients()
    # 未建池时返回 False
    assert await holder._recycle_pooled("stream", SimpleNamespace()) is False  # type: ignore[arg-type]

    first = holder._stream
    # 类型或实例不匹配时不误删
    assert await holder._recycle_pooled("short", first) is False
    assert await holder._recycle_pooled("stream", SimpleNamespace()) is False  # type: ignore[arg-type]

    # 匹配时回收并关闭旧池，下次访问拿到全新连接池
    assert await holder._recycle_pooled("stream", first) is True
    assert first.is_closed
    second = holder._stream
    assert second is not first
    # 重复回收同一旧引用不会误伤新池
    assert await holder._recycle_pooled("stream", first) is False
    assert holder._stream is second

    # 仍有活跃连接时不强制 aclose()，避免打断在途请求
    second._transport._pool._connections.append(_FakeConn(idle=False, closed=False))
    assert await holder._recycle_pooled("stream", second) is True
    assert not second.is_closed
    assert holder._stream is not second
    second._transport._pool._connections.clear()
    await holder.aclose()
    assert second.is_closed


async def test_miora_connection_recycles_stream_pool_on_enter_pool_timeout() -> None:
    client = MioraClient()
    first_stream = client._stream
    first_rpc = client._rpc

    def _boom_stream(*args, **kwargs):
        @asynccontextmanager
        async def _cm():
            raise httpx.PoolTimeout("stream pool full")
            yield  # pragma: no cover

        return _cm()

    first_stream.stream = _boom_stream  # type: ignore[method-assign]
    cred = MioraCredential(access_token="tok", refresh_token="ref", uid="u1")
    account = client._account(cred)

    with pytest.raises(httpx.PoolTimeout):
        async with client._connection(cred, account, "https://x.sandbox.cloudstudio.club/acp", "t"):
            pass  # pragma: no cover

    assert first_stream.is_closed
    assert client._stream is not first_stream
    # 建链阶段超时只回收 stream 池，不影响 rpc 池
    assert client._rpc is first_rpc
    await client.aclose()


async def test_miora_connection_recycles_rpc_and_control_pools_on_body_pool_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MioraClient()
    first_stream = client._stream
    first_rpc = client._rpc
    first_control = client._control

    async def _noop_enter(self):
        return self

    async def _noop_exit(self, exc_type, exc, tb):
        return None

    monkeypatch.setattr("src.provider.miora.client.AcpConnection.__aenter__", _noop_enter)
    monkeypatch.setattr("src.provider.miora.client.AcpConnection.__aexit__", _noop_exit)

    cred = MioraCredential(access_token="tok", refresh_token="ref", uid="u2")
    account = client._account(cred)

    with pytest.raises(httpx.PoolTimeout):
        async with client._connection(cred, account, "https://x.sandbox.cloudstudio.club/acp", "t"):
            raise httpx.PoolTimeout("rpc pool full")

    assert client._stream is first_stream
    assert first_rpc.is_closed
    assert first_control.is_closed
    assert client._rpc is not first_rpc
    assert client._control is not first_control
    await client.aclose()


async def test_recycled_idle_clients_stay_open_until_last_acp_session_finishes(monkeypatch):
    from src.provider.miora.acp import AcpConnection

    client = MioraClient()
    rpc, control = client._rpc, client._control
    cleanup = []

    async def enter(connection):
        return connection

    async def exit_connection(connection, *_args):
        # ACP holds the client between HTTP requests, even when httpcore has no active sockets.
        assert not connection.control_client.is_closed
        assert not connection.post_client.is_closed
        cleanup.append(connection)

    monkeypatch.setattr(AcpConnection, "__aenter__", enter)
    monkeypatch.setattr(AcpConnection, "__aexit__", exit_connection)
    credential = MioraCredential(access_token="fixture", uid="test")
    account = client._account(credential)
    endpoint = "https://fixture.sandbox.cloudstudio.club/acp"
    async with client._connection(credential, account, endpoint, "short-ticket") as healthy:
        with pytest.raises(httpx.PoolTimeout):
            async with client._connection(credential, account, endpoint, "short-ticket"):
                raise httpx.PoolTimeout("rpc pool full")
        assert cleanup and healthy not in cleanup
        assert not rpc.is_closed and not control.is_closed
        assert client._rpc is not rpc and client._control is not control
    assert cleanup[-1] is healthy
    assert rpc.is_closed and control.is_closed
    await client.aclose()


async def test_acp_post_cleans_up_when_aenter_fails_without_gen() -> None:
    from src.provider.miora.acp import AcpConnection

    class _NoGenContext:
        async def __aenter__(self):
            raise httpx.ConnectError("boom")

        async def __aexit__(self, *args):  # pragma: no cover - __aenter__ raises
            return None

    fake_client = SimpleNamespace(stream=lambda *a, **k: _NoGenContext())
    conn = AcpConnection(fake_client, "https://x.sandbox.cloudstudio.club/acp", "tok")  # type: ignore[arg-type]
    await conn._post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    err = await conn._queue.get()
    assert isinstance(err, httpx.ConnectError)
