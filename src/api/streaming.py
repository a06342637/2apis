"""SSE 流包装：长空隙插入心跳帧（防反向代理空闲超时断流）。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from anyio import CancelScope
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive

from ..compat.openai.errors import error_payload
from ..engine.context_stream import ContextBoundIterator
from ..engine.sse import SSE_COMMENT
from ..provider.base import UpstreamTurnFailure, aclose_stream

logger = logging.getLogger(__name__)

# 上游思考/排队时可能长时间不吐字节；nginx proxy_read_timeout 默认 60s，
# 空闲超过它就会断开连接。SSE 注释帧被客户端忽略，只为保活。
KEEPALIVE_SECONDS = 15.0

# 非流式保活字节：JSON 允许任意前导空白（RFC 8259 §2 `JSON-text = ws value ws`），
# 解析器（Python json / JS JSON.parse / Go encoding/json）都照常接受
# `"\n\n{\"a\":1}"`。发换行比发空格更不容易被中间盒做行首嗅探改写。
JSON_KEEPALIVE_BYTES = b"\n"

# 首帧宽限（秒）：先不发 200 头，等上游第一帧到达再决定状态码。
# 未出帧时可把无效请求改为 400、运营暂停改为 503；等不到则照常发头继续流，
# **不能取消在途取帧任务**——取消会穿透关闭上游流，慢上下文首字 40–71s
# 的请求会被误杀成空回复。
STREAM_START_GRACE_SECONDS = 5.0
MIORA_START_GRACE_SECONDS = 30.0


async def _wait_for_disconnect(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        # Queued ASGI messages can be returned without suspending the listener.
        await asyncio.sleep(0)


async def wait_before_response(tasks: set[asyncio.Future[Any]], *, receive: Receive | None,
                               timeout: float | None = None) -> set[asyncio.Future[Any]]:
    """Wait after reading the body, while this code owns ASGI receive exclusively."""
    disconnected = (
        asyncio.create_task(_wait_for_disconnect(receive)) if receive is not None else None
    )
    try:
        waiting = tasks if disconnected is None else tasks | {disconnected}
        done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if disconnected is not None and disconnected in done:
            disconnected.result()
            raise ClientDisconnect()
        return done
    finally:
        if disconnected is not None:
            # The response (including its own listener) can take over only after we exit.
            disconnected.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(disconnected, return_exceptions=True)


async def with_keepalive(frames: AsyncIterator[bytes],
                         interval: float | None = None,
                         keepalive_frame: bytes = SSE_COMMENT, *,
                         first_interval: float | None = None) -> AsyncIterator[bytes]:
    """在上游无输出的空隙插入心跳帧。

    `keepalive_frame` 由出口协议决定：chat / Responses 用 SSE 注释帧（被客户端
    忽略），Anthropic 用具名 `event: ping`（部分客户端只解析 `event:` 行，注释帧
    对它们等于没有字节，长静默下仍会判超时）。

    `interval=None` 读模块常量 `KEEPALIVE_SECONDS`（运行期读而非默认参数，
    否则 import 时就定死，测试无法缩短）。

    实现要点：取下一帧用**可复用的 Task** 而不是 `wait_for(anext(...))`。
    后者在超时时会 cancel 掉 `anext` 协程，取消会穿透进上游生成器并把
    它关闭——心跳反而变成了断流。这里用 `asyncio.wait` 与定时器竞争，
    超时只发心跳、待取帧的 Task 继续存活。
    """
    if interval is None:
        interval = KEEPALIVE_SECONDS
    iterator = ContextBoundIterator(frames)
    pending: asyncio.Task[bytes] | None = None
    ticker: asyncio.Task[None] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(iterator))
            ticker = asyncio.ensure_future(asyncio.sleep(first_interval or interval))
            first_interval = None
            done, _ = await asyncio.wait({pending, ticker},
                                         return_when=asyncio.FIRST_COMPLETED)
            pending_ready = pending in done
            ticker_ready = ticker in done
            # 两个任务同时就绪时先发心跳、再处理就绪的帧：避免上游憋满整个
            # interval 恰好出帧时把这一拍心跳吞掉。
            if ticker_ready:
                ticker.cancel()
                yield keepalive_frame
            if pending_ready:
                try:
                    frame = pending.result()
                except StopAsyncIteration:
                    return
                pending = None
                yield frame
    finally:
        # 客户端断开 / 生成器关闭：清掉在途任务，避免 "Task was destroyed"。
        # cancel() 只是「请求取消」，必须 await 到任务真正结束再退出——否则
        # 生成器所在事件循环很快回收，任务以 pending 状态被销毁并打印告警。
        with CancelScope(shield=True):
            try:
                if ticker is not None:
                    ticker.cancel()
                    await asyncio.gather(ticker, return_exceptions=True)
            finally:
                try:
                    if pending is not None:
                        if not pending.done():
                            pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                finally:
                    # 提前结束时 `async for` 不会关闭源流；取消 scope 也不能
                    # 中断显式关闭，否则账号并发许可只能等 GC 归还。
                    await aclose_stream(iterator)


async def _first_then(first: bytes, iterator: AsyncIterator[bytes],
                      ) -> AsyncIterator[bytes]:
    """已取到首帧：先回填，再续拉内层迭代器。

    `finally` 必须显式关闭内层：消费方提前 `break` / `aclose()` 时 `async for`
    不会关闭它，上游流的节流名额要等 GC 才归还——突发断连会把上游并发槽占满。
    """
    try:
        yield first
        async for frame in iterator:
            yield frame
    finally:
        await aclose_stream(iterator)


async def _after_pending(pending: asyncio.Task[bytes],
                         iterator: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """宽限期已过：先发头，再等同一个在途取帧任务（不取消、不重取）。

    `finally` 显式关闭内层迭代器：消费方提前 `break` / `aclose()` 时 `async
    for` 不会关闭它，上游流的节流名额只能等 GC 归还。客户端断开时外层任务
    被取消，取消会穿透进 `await pending`，故这里不必再手动取消在途任务。
    """
    try:
        try:
            first = await pending
        except StopAsyncIteration:
            return
        yield first
        async for frame in iterator:
            yield frame
    finally:
        await aclose_stream(iterator)


class _OwnedSSEIterator:
    """首帧任务与源流共用一个幂等所有者，正文和响应收尾均可释放。"""

    def __init__(self, iterator: AsyncIterator[bytes],
                 release: Callable[[], None] | None = None):
        self._iterator = iterator
        self._pending: asyncio.Task[bytes] | None = None
        self._release = release
        self._closed = False

    def prefetch(self) -> asyncio.Task[bytes]:
        self._iterator = ContextBoundIterator(self._iterator)
        read = anext(self._iterator)
        try:
            self._pending = asyncio.ensure_future(read)
        except BaseException:
            read.close()
            raise
        return self._pending

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await anext(self._iterator)

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        with CancelScope(shield=True):
            try:
                if self._pending is not None:
                    if not self._pending.done():
                        self._pending.cancel()
                    # 已完成的任务也要取走异常：宽限之后、发送响应头之前仍可能失败。
                    await asyncio.gather(self._pending, return_exceptions=True)
            finally:
                try:
                    await aclose_stream(self._iterator)
                finally:
                    # 配额在生成器启动前已准入；未启动或关闭失败也必须归还。
                    if self._release is not None:
                        self._release()


class _OwnedSSEResponse(StreamingResponse):
    """即使发送响应头失败、正文从未迭代，也归还预取任务与源流。"""

    def __init__(self, frames, owner: _OwnedSSEIterator, media_type: str):
        self._owner = owner
        super().__init__(frames, media_type=media_type,
                         headers={"Cache-Control": "no-store, no-transform",
                                  "X-Accel-Buffering": "no"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await aclose_stream(self.body_iterator)
                finally:
                    await self._owner.aclose()


async def respond_with_stream_start(frames: AsyncIterator[bytes],
                                    terminal: dict[str, str],
                                    media_type: str = "text/event-stream",
                                    release: Callable[[], None] | None = None,
                                    *, receive: Receive | None = None,
                                    start_grace: float | None = None,
                                    ) -> Response:
    """拉首帧后再发响应头：无效请求返回 400，运营暂停返回 503。

    `terminal` 由 `Executor.stream(on_terminal=...)` 在整条回退链**未出帧就用尽**
    时写入 `{"code": ..., "message": ...}`。此前 200 头先发出，随后只能吐错误帧，
    SDK 把「内容风控 / 上下文超限 / 坏图 / 工具 schema 拒收」当成成功响应继续重试。

    改判 `invalid_request` 为 400、`service_paused` 为 503，已提交的上游回合明确失败时
    按原因返回 403（上游拒绝访问）、400（上游拒答）、422（云端工具被拦截）
    或 502（上游空回复、回合未完成或工具响应无效）；
    其余终态（`no_healthy_credential` 等）维持 200 错误帧，
    避免改掉既有 503 / 排队语义。宽限内无首帧 → 照旧发头，取帧任务保留。
    """
    owner = _OwnedSSEIterator(frames, release)
    try:
        pending = owner.prefetch()
        grace_wait = asyncio.sleep(start_grace or STREAM_START_GRACE_SECONDS)
        try:
            grace = asyncio.ensure_future(grace_wait)
        except BaseException:
            grace_wait.close()
            raise
        try:
            done = await wait_before_response({pending, grace}, receive=receive)
        finally:
            grace.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(grace, return_exceptions=True)
        if pending not in done:                    # 宽限到点：发头，继续等原任务
            return _OwnedSSEResponse(_after_pending(pending, owner), owner, media_type)
        try:
            first = pending.result()
        except StopAsyncIteration:
            await owner.aclose()                  # 空流：保持原有 200 空 body
            return StreamingResponse(b"", media_type=media_type)
        code = terminal.get("code", "")
        status = {"invalid_request": 400, "service_paused": 503,
                  "upstream_tool_blocked": 422, "upstream_empty_response": 502,
                  "upstream_incomplete_response": 502,
                  "upstream_edge_blocked": 403,
                  "upstream_access_denied": 403, "upstream_refusal": 400,
                  "account_queue_full": 503, "account_queue_timeout": 503,
                  "upstream_invalid_tool_response": 502,
                  "upstream_upload_timeout": 504, "upstream_upload_repeat": 422,
                  "upstream_upload_too_large": 413}.get(code)
        if status is not None:
            await owner.aclose()
            return JSONResponse(
                error_payload(terminal.get("message", ""), code, status),
                status_code=status)
        return _OwnedSSEResponse(_first_then(first, owner), owner, media_type)
    except BaseException:                    # 构造失败 / 客户端断开 / 任务被取消
        await owner.aclose()
        raise


# 保活已提交 200 之后上游才失败时的正文：状态码已经发出去了，改不回来，只能
# 给一个可解析的 JSON 错误体（比截断强：截断的 JSON 在客户端是解码异常，
# 完全看不出是上游问题）。文案固定，不回显上游正文。
LATE_FAILURE_PAYLOAD: dict[str, Any] = {
    "error": {
        "message": "upstream request failed after the response had started",
        "type": "api_error",
        "code": "upstream_error",
        "status": 502,
    }
}


def _dumps(payload: Any) -> bytes:
    """与 `JSONResponse.render` 逐字节一致（分隔符/allow_nan 都对齐）。"""
    return json.dumps(payload, ensure_ascii=False, allow_nan=False,
                      indent=None, separators=(",", ":")).encode("utf-8")


async def respond_with_keepalive(
        work: Callable[[], Awaitable[Any]],
        *, grace: float,
        convert: Callable[[dict[str, Any]], Any] | None = None,
        release: Callable[[], None] | None = None,
        encode: Callable[[Any], AsyncIterator[bytes]] | None = None,
        receive: Receive | None = None) -> Response:
    """非流式出口的保活（`nonstream_keepalive_seconds`，默认 0 关闭）。

    **宽限期设计**：先等 `grace` 秒；关闭保活（`grace <= 0`）时直接等完整结果。

    - 期间完成 → 返回普通 `JSONResponse`：状态码、`Content-Length`、字节内容
      与不开保活时**完全一致**，异常也照常抛给上层异常处理器（400/503 不变）。
    - 超时 → 才提交 200 + chunked，先吐空白字节再补正文。

    为什么不一开始就用 `StreamingResponse`：那样 200 在聚合前就发出去了，
    之后任何失败（无可用凭证 503 / 请求无效 400）都改不回来。宽限期把
    「改不回来」的窗口压到只有真正超过 `grace` 的请求。

    空白字节合法：RFC 8259 §2 规定 `JSON-text = ws value ws`，值前允许任意
    空白，故 `"\\n\\n{...}"` 仍是合法 JSON（Python `json.loads` / JS
    `JSON.parse` 均已实测接受）。
    """
    task = asyncio.ensure_future(work())
    try:
        done = await wait_before_response({task}, receive=receive,
                                          timeout=grace if grace > 0 else None)
    except BaseException:
        # 客户端断开 / 上层取消：必须把工作协程一起收掉，否则它继续跑完整个
        # 上游调用（真实计费）却没人接收结果。
        try:
            task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(task, return_exceptions=True)
        finally:
            if release is not None:
                release()
        raise
    if task in done:
        if encode is not None:
            try:
                completion = task.result()
                payload = convert(completion) if convert else completion
            except BaseException:
                if release is not None:
                    release()
                raise
            return respond_with_encoded_json(payload, encode=encode, release=release)
        try:
            completion = task.result()
        finally:
            if release is not None:
                release()
        return JSONResponse(convert(completion) if convert else completion)
    return _ManagedJSONResponse(
        lambda finish: _json_frames(task, grace, convert, finish, encode), release, task)


async def _json_frames(task: asyncio.Task[dict[str, Any]], interval: float,
                       convert: Callable[[dict[str, Any]], Any] | None,
                       release: Callable[[], None] | None,
                       encode: Callable[[Any], AsyncIterator[bytes]] | None = None
                       ) -> AsyncIterator[bytes]:
    """慢请求的正文生成器：空闲 `interval` 秒就吐一个空白字节。"""
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=interval)
            if not task.done():
                yield JSON_KEEPALIVE_BYTES
        try:
            completion = task.result()
        except asyncio.CancelledError:
            raise
        except UpstreamTurnFailure as error:
            yield _dumps(error_payload(error.public_message, error.error_code, error.status_code))
            return
        except Exception:  # noqa: BLE001 - 已提交 200，只能写进正文
            logger.warning("非流式保活：200 已提交后上游才失败，正文降级为错误体",
                           exc_info=True)
            yield _dumps(LATE_FAILURE_PAYLOAD)
            return
        payload = convert(completion) if convert else completion
        if encode is None:
            yield _dumps(payload)
        else:
            frames = _encoded_frames(payload, encode, None)
            try:
                async for frame in frames:
                    yield frame
            finally:
                with CancelScope(shield=True):
                    await aclose_stream(frames)
    finally:
        try:
            if not task.done():
                task.cancel()
                # ASGI disconnect 会取消整个 anyio scope，清理须免于其重复取消。
                with CancelScope(shield=True):
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            if release is not None:
                release()


def respond_with_encoded_json(
    payload: Any, *, encode: Callable[[Any], AsyncIterator[bytes]],
    release: Callable[[], None] | None = None,
) -> StreamingResponse:
    """按块输出 JSON，避免大文件 base64 与完整响应在内存里同时展开。"""
    return _ManagedJSONResponse(lambda finish: _encoded_frames(payload, encode, finish), release)


class _ManagedJSONResponse(StreamingResponse):
    """响应头阶段断开也释放准入名额，即使 body 尚未开始迭代。"""

    def __init__(self, frames_for, release, task=None):
        self._release_callback = release
        self._released = False
        self._work = task
        super().__init__(frames_for(self._release_once),
                         media_type="application/json",
                         headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    def _release_once(self):
        if not self._released:
            self._released = True
            if self._release_callback is not None:
                self._release_callback()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                with CancelScope(shield=True):
                    await aclose_stream(self.body_iterator)
            finally:
                try:
                    if self._work is not None and not self._work.done():
                        self._work.cancel()
                        with CancelScope(shield=True):
                            await asyncio.gather(self._work, return_exceptions=True)
                finally:
                    self._release_once()


async def _encoded_frames(payload, encode, release) -> AsyncIterator[bytes]:
    frames = None
    try:
        frames = encode(payload)
        async for frame in frames:
            yield frame
    finally:
        try:
            if frames is not None:
                with CancelScope(shield=True):
                    await aclose_stream(frames)
        finally:
            if release is not None:
                release()
