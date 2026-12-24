"""渠道客户端的懒建 HTTP 连接池。

7 个渠道各写一份「两个懒建 client + aclose」，差异只有 `@property` 与方法
两种写法。统一成 property：调用点一律 `self._stream` / `self._short`。

为什么懒建：绝大多数请求只用其中一条池（聊天走 stream、探活走 short），
两个都预建会白占一份连接池；而未建的那条在 `aclose()` 里跳过即可。

**按凭证分池**（出口 IP 粘性）：`CREDENTIAL_PROXY_POOL` 非空时，同一凭证的
请求固定走同一个出口代理。`httpx` 的代理是连接池级参数，所以每条出口各建
一份池（`_pools[(流/短, 代理)]`）——不能在同一 client 上按请求换代理。
上下文里的凭证 id 由 engine 层设置（`request_context.get_credential_id`）。
未配置池时行为与之前逐字节一致（始终只有一条池）。

**出口熔断**（C1）：健康状态挂在池上而不是这里——`build_client` 返回的 client
自带 `EgressBreaker` 钩子（按代理 URL 记失败/到期），所以「取哪条池」这层
不需要任何健康判断，也不会因为某个出口坏了而重建/丢弃连接池。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import httpx
from anyio import CancelScope

from ..request_context import get_credential_id
from .proxy import SHORT_TIMEOUT, STREAM_TIMEOUT, build_client, credential_proxy

logger = logging.getLogger(__name__)


def _pool_stats(client: httpx.AsyncClient) -> tuple[int, int, int, int, int] | None:
    """Return (total, active, idle, closed, queued) for an httpcore pool, or None."""
    pool = getattr(getattr(client, "_transport", None), "_pool", None)
    connections = getattr(pool, "_connections", None)
    requests = getattr(pool, "_requests", None)
    if connections is None or requests is None:
        return None
    idle = sum(1 for conn in connections if conn.is_idle())
    closed = sum(1 for conn in connections if conn.is_closed())
    active = len(connections) - idle - closed
    return len(connections), active, idle, closed, len(requests)


def _pool_snapshot(client: httpx.AsyncClient) -> str:
    """Summarize httpcore pool state for PoolTimeout diagnostics."""
    stats = _pool_stats(client)
    if stats is None:
        return "pool=unknown"
    total, active, idle, closed, queued = stats
    return (
        f"connections={total} active={active} idle={idle} "
        f"closed={closed} queued={queued}"
    )


class LazyClients:
    """`_stream` / `_short` 两条按需建立的连接池 + 统一释放。

    子类在 `__init__` 里设置 `_stream_client` / `_short_client` / `_proxy`
    （前三项为 None 表示「按需自建」）。显式注入的 client（测试替身）永远优先，
    且不参与按凭证分池——替身本来就不出网。

    `_pools` 由本类懒初始化（子类普遍不调 `super().__init__`，不能依赖构造）。
    """

    _stream_client: httpx.AsyncClient | None
    _short_client: httpx.AsyncClient | None
    _proxy: str | None

    def _effective_proxy(self) -> str | None:
        """当前请求的出口：显式动态渠道代理优先，其次凭证池分配与渠道级 `PROVIDER_PROXIES`。"""
        resolver = getattr(self, "_proxy_resolver", None)
        if resolver is not None:
            dynamic = resolver()
            if dynamic is not None:
                return dynamic
        return credential_proxy(get_credential_id()) or self._proxy

    def _pooled(self, timeout: httpx.Timeout, kind: str) -> httpx.AsyncClient:
        proxy = self._effective_proxy()
        pools: dict[tuple[str, str | None], httpx.AsyncClient] | None = getattr(
            self, "_pools", None)
        if pools is None:
            pools = {}
            self._pools = pools
        key = (kind, proxy)
        client = pools.get(key)
        if client is None:
            client = self._build_http_client(timeout, proxy)
            pools[key] = client
        return client

    def _build_http_client(self, timeout: httpx.Timeout, proxy: str | None) -> httpx.AsyncClient:
        return build_client(timeout=timeout, proxy=proxy)

    @property
    def _stream(self) -> httpx.AsyncClient:
        """流式请求池：读无上限（SSE 长连接），写 60s（大 payload 也要发完）。"""
        if self._stream_client is not None:
            return self._stream_client
        return self._pooled(STREAM_TIMEOUT, "stream")

    @property
    def _short(self) -> httpx.AsyncClient:
        """短请求池（探活 / 额度 / 模型列表）：整体 30s。"""
        if self._short_client is not None:
            return self._short_client
        return self._pooled(SHORT_TIMEOUT, "short")

    @asynccontextmanager
    async def _lease_pool_clients(self, *clients: httpx.AsyncClient) -> AsyncIterator[None]:
        """Pin each captured client until its protocol session (including cleanup) exits."""
        leases: dict[httpx.AsyncClient, int] = getattr(self, "_pool_leases", {})
        self._pool_leases = leases
        unique = dict.fromkeys(clients)
        for client in unique:
            leases[client] = leases.get(client, 0) + 1
        try:
            yield
        finally:
            retired = getattr(self, "_retired_pools", ())
            drained = []
            for client in unique:
                remaining = leases[client] - 1
                if remaining:
                    leases[client] = remaining
                else:
                    del leases[client]
                    if client in retired:
                        drained.append(client)
            for client in drained:
                await self._close_retired(client)

    async def _close_retired(self, client: httpx.AsyncClient) -> None:
        # 保留未关成功的池供 shutdown 再清理；断连时仍尽量完成本地清理。
        with CancelScope(shield=True), suppress(Exception):
            await asyncio.wait_for(client.aclose(), timeout=2.0)
            self._retired_pools.discard(client)

    async def _recycle_pooled(
        self, kind: str, failed_client: httpx.AsyncClient
    ) -> bool:
        """Drop a PoolTimeout-exhausted pooled client so new requests recover safely."""
        pools: dict[tuple[str, str | None], httpx.AsyncClient] | None = getattr(
            self, "_pools", None
        )
        if not pools:
            return False
        matched_key: tuple[str, str | None] | None = None
        for key, candidate in pools.items():
            if key[0] == kind and candidate is failed_client:
                matched_key = key
                break
        if matched_key is None:
            return False
        pools.pop(matched_key)
        stats = _pool_stats(failed_client)
        active = stats[1] if stats is not None else 0
        logger.warning(
            "回收耗尽的连接池 kind=%s proxy=%s %s",
            kind,
            bool(matched_key[1]),
            _pool_snapshot(failed_client),
        )
        retired: set[httpx.AsyncClient] = getattr(self, "_retired_pools", set())
        self._retired_pools = retired
        retired.add(failed_client)
        # httpcore 显示空闲，不代表没有 ACP 会话下一步还要发回调或 DELETE。
        if active == 0 and failed_client not in getattr(self, "_pool_leases", {}):
            await self._close_retired(failed_client)
        return True

    async def aclose(self) -> None:
        """释放全部池（默认池 + 各出口池）；从未建立的跳过。"""
        clients = [self._stream_client, self._short_client]
        clients.extend(getattr(self, "_pools", {}).values())
        retired = getattr(self, "_retired_pools", set())
        clients.extend(retired)
        for client in clients:
            if client is not None:
                await client.aclose()
        retired.clear()
