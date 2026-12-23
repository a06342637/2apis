"""服务端日志页的数据出口：`GET /api/logs` 与 `GET /api/logs/stream`（E3）。

**只读、admin-only**：日志里即便已脱敏，也带着路由、上游错误文案与请求 ID，
是运维视角的全量视图；不提供任何写入/执行入口——页面上没有输入框能影响
服务，订阅者只能读。

关闭方式：热更项 `log_buffer_lines = 0`，两个端点都回 404（与 `/metrics`
关闭时的口径一致），而不是回空列表——「页面关了」和「确实没有日志」必须
能区分。

SSE 与 `/api/stats/events/stream` 同一范式（有界缓冲、每订阅者上限、
超限 429 + `Retry-After`、15s 注释帧、`Cache-Control: no-store` +
`X-Accel-Buffering: no`）。差异只有两处：

1. **首帧回放**：先把缓冲里的最近 N 行按旧→新发一遍，再转实时。否则打开
   页面是一条空白，要等到下一条日志才知道连上了。回放与实时用 `seq` 去重：
   订阅先建、快照后取，两者交叠的那几行只发一次。
2. 每行都是独立 JSON，前端按 `seq` 排序/去重。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.rbac import require_admin
from ..compat.openai.errors import error_payload
from ..stats.live import Subscription, TooManySubscribers
from ..webapp.log_buffer import (
    LogBuffer,
    extract_credential_id,
    infer_logger_provider,
    sync_root_handler,
)
from .deps import Services, principal_from_request

# 心跳间隔：与统计实时流同一口径（代理通常在 60s 断静默连接）。
HEARTBEAT_SECONDS = 15.0

# 非流式端点默认返回行数；上限由缓冲容量决定（不能超过实际保留的行）。
DEFAULT_LOG_LIMIT = 200

CATEGORIES = {
    "backup": ("src.remote_backup.service", "src.db.backup", "src.api.admin_backups",
               "src.tasks.backup"),
    "miora-lifecycle": ("src.credentials.miora_lifecycle",),
    "maintenance-queue": ("src.tasks.maintenance",),
}

_DISABLED = error_payload("log page disabled", "not_found", 404)


def _enrich_line(
    line: dict[str, Any],
    lookup: dict[str, tuple[str, str | None]] | None = None,
    credentials: Any | None = None,
) -> dict[str, Any]:
    cid = line.get("credential_id") or extract_credential_id(str(line.get("message") or ""))
    provider = line.get("provider")
    name: str | None = None
    if cid:
        if lookup is not None and cid in lookup:
            known_provider, name = lookup[cid]
            provider = provider or known_provider
        elif credentials is not None:
            provider = provider or credentials.provider_of(cid)
            name = credentials.nickname_of(cid)
    provider = provider or infer_logger_provider(str(line.get("logger") or ""))
    if not provider and not cid and not name:
        return line
    enriched = dict(line)
    if provider:
        enriched["provider"] = provider
    if cid:
        enriched["credential_id"] = cid
    if name:
        enriched["credential_name"] = name
    return enriched


def _enrich_batch(lines: list[dict[str, Any]], credentials: Any | None) -> list[dict[str, Any]]:
    lookup = (
        {row["id"]: (row["provider"], row["nickname"] or None) for row in credentials.list_all()}
        if credentials is not None
        else None
    )
    return [_enrich_line(line, lookup=lookup) for line in lines]


def _sse_frame(line: dict[str, Any]) -> str:
    """一帧 SSE：与统计实时流同格式（单行 `data:` + 空行）。"""
    return f"data: {json.dumps(line, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _stream_logs(request: Request, buffer: LogBuffer,
                       subscription: Subscription, *, limit: int,
                       credentials: Any | None = None,
                       heartbeat: float = HEARTBEAT_SECONDS) -> AsyncIterator[str]:
    """SSE 主体：注释帧 → 回放快照 → 实时推送（按 seq 去重）→ 断开即注销。

    `finally` 注销是硬要求：客户端关标签页时生成器被取消，漏注销会把
    订阅槽位耗到全员 429。
    """
    services = getattr(getattr(getattr(request, "app", None), "state", None), "services", None)
    creds = credentials if credentials is not None else getattr(services, "credentials", None)
    try:
        # 首条注释帧：让 EventSource 立刻进入 OPEN，页面不必等到第一行真实日志。
        yield ": connected\n\n"
        last_seq = 0
        for line in _enrich_batch(buffer.snapshot(limit=limit), creds):
            last_seq = max(last_seq, int(line.get("seq") or 0))
            yield _sse_frame(line)
        while True:
            if await request.is_disconnected():
                return
            # 热更关闭日志页：结束流（浏览器会自动重连并拿到 404，页面显示关闭状态）。
            if not buffer.enabled:
                return
            batch = subscription.drain()
            if batch:
                for line in batch:
                    seq = int(line.get("seq") or 0)
                    # 快照与 push 可能交叠（订阅先建、快照后取）：按 seq 去重。
                    if seq <= last_seq:
                        continue
                    last_seq = seq
                    yield _sse_frame(_enrich_line(line, credentials=creds))
                continue
            try:
                await asyncio.wait_for(subscription.wakeup.wait(), timeout=heartbeat)
            except TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        buffer.hub.unsubscribe(subscription)


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    buffer = services.log_buffer

    @router.get("/api/logs")
    async def list_logs(principal=Depends(principal_from_request),
                        limit: int = DEFAULT_LOG_LIMIT,
                        request_id: str | None = None,
                        since: str | None = None,
                        level: str | None = None, category: str = ""):
        """最近 N 行（旧→新）；可按 `request_id` / 时间窗 / 级别过滤。"""
        require_admin(principal)
        sync_root_handler(buffer)          # 热更从 0 打开后无需重启即可挂上
        try:
            since_ts = int(since) if since not in (None, "") else None
        except ValueError:
            return JSONResponse(
                status_code=400,
                content=error_payload(
                    f"since 必须是 epoch 秒整数，收到 {since!r}",
                    "invalid_request", 400))
        loggers = CATEGORIES.get(category, ())
        repo = services.log_repo
        creds = getattr(services, "credentials", None)
        if repo is not None and repo.enabled:
            capacity = repo.capacity()
            clamped = max(1, min(limit, capacity))
            rows = repo.query(limit=clamped, request_id=request_id,
                              since=since_ts, level=level, loggers=loggers)
            return {"lines": _enrich_batch(rows, creds),
                    "capacity": capacity, "limit": clamped,
                    "persisted": True}
        if not buffer.enabled:
            return JSONResponse(status_code=404, content=_DISABLED)
        capacity = buffer.capacity()
        clamped = max(1, min(limit, capacity))
        needs_filter = bool(loggers or request_id or since_ts is not None or level)
        lines = buffer.snapshot(limit=None if needs_filter else clamped)
        if loggers:
            lines = [line for line in lines if line["logger"] in loggers]
        if request_id:
            lines = [line for line in lines if line.get("request_id") == request_id]
        if since_ts is not None:
            lines = [line for line in lines if line.get("ts", 0) >= since_ts]
        if level:
            wanted = level.upper()
            lines = [line for line in lines if line.get("level") == wanted]
        if needs_filter:
            lines = lines[-clamped:]
        return {"lines": _enrich_batch(lines, creds),
                "capacity": capacity, "limit": clamped,
                "persisted": False}

    @router.get("/api/logs/stream")
    async def stream_logs(request: Request,
                          principal=Depends(principal_from_request),
                          limit: int = DEFAULT_LOG_LIMIT):
        """实时流（SSE）：先回放最近 N 行，再逐条推送新行。"""
        require_admin(principal)
        sync_root_handler(buffer)
        if not buffer.enabled:
            return JSONResponse(status_code=404, content=_DISABLED)
        try:
            subscription = buffer.hub.subscribe()
        except TooManySubscribers:
            return JSONResponse(
                status_code=429,
                content=error_payload("too many log subscribers",
                                      "rate_limit_exceeded", 429),
                headers={"Retry-After": "10"})
        buffer.bind_loop(asyncio.get_running_loop())
        capacity = buffer.capacity()
        return StreamingResponse(
            _stream_logs(request, buffer, subscription,
                         limit=max(1, min(limit, capacity))),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                     "Connection": "keep-alive"},
        )

    return router
