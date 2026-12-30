"""Miora ACP 的双通道 HTTP 传输：GET 通知流 + POST JSON-RPC。

控制请求通常返回 202，实际结果在 GET 流；prompt 的结果也可能通过
POST SSE 返回。两个流汇入同一有界队列，消费端按请求 id 匹配结果。
"""

from __future__ import annotations

import asyncio
import json
import logging
from asyncio import ensure_future as _ensure_future
from asyncio import shield as _shield
from asyncio import wait as _wait
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from dataclasses import dataclass
from typing import Any

import httpx
from anyio import CancelScope

from ...engine.sse import iter_frames
from ..base import (
    ErrKind,
    EventKind,
    UpstreamHTTPError,
    UpstreamIncompleteResponse,
    UpstreamProtocolViolation,
    read_body_bounded,
    retry_hints,
)
from . import diagnostics
from .events import SUCCESS_STOP_REASONS, classify_status, parse_update

logger = logging.getLogger(__name__)
_FAILED_STOP_REASONS = ("error", "failed", "cancelled", "canceled", "refusal")

# Prompt 与控制 RPC 用不同预算：有真实模型输出时可持续 20 分钟，
# 但空闲、噪声心跳及异常上游不能无限占用同一个账号。
PROMPT_MAX_SECONDS = 1200.0
PERMISSION_REPLY_TIMEOUT_SECONDS = 5.0
POST_CLOSE_GRACE_SECONDS = 0.25
_AFTER_DENIAL_INCOMPLETE = (
    "Miora turn ended without confirmation after denying cloud-tool permission"
)


class AcpHTTPError(UpstreamHTTPError):
    """运行时短票失败不作为账号长期登录票失效处理。"""

    @staticmethod
    def classify_status(status: int, body: bytes) -> ErrKind:
        return ErrKind.SOFT if status == 401 else classify_status(status, body)


@dataclass(frozen=True, slots=True)
class _PromptPostEOF:
    """POST prompt SSE 已结束，但该流没有给出当前请求的 RPC 终态。"""

    request_id: int


@dataclass(frozen=True, slots=True)
class AcpPermissionDenied:
    """Local signal: the transport acknowledged our cancellation, not an upstream frame."""

    tool_call_id: str


def _denied_tool_id(frame: dict, session_id: str) -> str | None:
    params = frame.get("params")
    if not isinstance(params, dict) or params.get("sessionId") != session_id:
        return None
    tool = params.get("toolCall")
    tool_id = tool.get("toolCallId") if isinstance(tool, dict) else None
    return tool_id if isinstance(tool_id, str) and 0 < len(tool_id) <= 256 else None


async def jsonrpc_frames(response: httpx.Response) -> AsyncIterator[dict]:
    async for frame in iter_frames(response.aiter_bytes()):
        if frame.event not in ("", "message"):
            continue
        try:
            value = json.loads(frame.data)
        except ValueError as error:
            raise UpstreamProtocolViolation("Miora ACP 返回了无效 JSON") from error
        # GET 流也会给连接控制/心跳 JSON；官方传输仅派发 JSON-RPC 帧。
        if not isinstance(value, dict) or "jsonrpc" not in value:
            continue
        if value["jsonrpc"] == "":
            continue  # Miora session/load 心跳与快照控制通知使用空版本字段。
        if value["jsonrpc"] != "2.0":
            raise UpstreamProtocolViolation("Miora ACP 返回了无效 JSON-RPC 帧")
        yield value


def _check_callback_ack(frame: dict, is_callback_reply: bool) -> None:
    # A failure in the HTTP reply to our callback response is not a prompt result.
    # The reply body can contain a JSON-RPC error even when the transport status is 200.
    if is_callback_reply and "error" in frame:
        raise UpstreamProtocolViolation("Miora ACP did not acknowledge the callback reply")


async def _finish_shielded(awaitable: Any) -> None:
    """Ensure stream cleanup completes even under asyncio.timeout / TaskGroup cancellation."""
    task = _ensure_future(awaitable)
    cancelled = False
    with CancelScope(shield=True):
        while not task.done():
            try:
                await _shield(task)
            except asyncio.CancelledError:
                cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _run_cancel_once(awaitable: Any) -> None:
    """Isolate httpx/httpcore cleanup from repeated asyncio.Task.cancel() calls.

    httpcore's AsyncShieldCancellation relies on anyio.CancelScope(shield=True),
    which does not shield raw asyncio.Task.cancel(). Running the HTTP stream in
    a dedicated child task ensures it receives at most one cancellation so
    AsyncHTTP11Connection._response_closed() cannot be aborted mid-cleanup.
    """
    inner = _ensure_future(awaitable)
    try:
        await _shield(inner)
    except asyncio.CancelledError:
        inner.cancel()
        with suppress(asyncio.CancelledError):
            await _finish_shielded(inner)
        raise


class _WireFrame(dict):
    """Only local transport code sets the source, never a JSON property."""

    def __init__(self, frame: dict, source: str):
        super().__init__(frame)
        self.source = source


class AcpConnection:
    """单请求连接；关闭只释放连接，不删除项目、运行时或会话。"""

    def __init__(self, client: httpx.AsyncClient, endpoint: str, token: str,
                 *, timeout: float = 300, post_client: httpx.AsyncClient | None = None,
                 control_client: httpx.AsyncClient | None = None) -> None:
        self.client = client
        self.post_client = post_client if post_client is not None else client
        self.control_client = control_client if control_client is not None else self.post_client
        self.endpoint = endpoint
        self.headers = {"Authorization": f"Bearer {token}"}
        self.timeout = timeout
        # 单帧上限仍沿用 SSE 的8MiB；4帧队列施加背压，避免低内存机器堆积大缓冲。
        self._queue: asyncio.Queue[dict | Exception | _PromptPostEOF] = asyncio.Queue(maxsize=4)
        self._next_id = 0
        self._active_method = ""
        self.prompt_callback_seen = False
        self.prompt_callback_count = 0
        self.prompt_terminal_source = "unknown"
        self.prompt_stop_reason = "missing"
        self._context: Any = None
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> AcpConnection:
        self._context = self.client.stream(
            "GET", self.endpoint, headers={**self.headers, "Accept": "text/event-stream"})
        response = None
        entered = False
        try:
            # 流式池 read=None；建链阶段须另设截止时间，不能无限等待响应头。
            async with asyncio.timeout(min(self.timeout, 30)):
                response = await self._context.__aenter__()
                if response.status_code >= 400:
                    body = await read_body_bounded(response)
                    raise AcpHTTPError(response.status_code, body,
                                       **retry_hints(response.headers, body=body))
                connection = response.headers.get("Acp-Connection-Id")
                if not connection:
                    raise UpstreamProtocolViolation("Miora ACP 缺少连接标识")
                self.headers["Acp-Connection-Id"] = connection
                self._reader = asyncio.create_task(self._read(response))
            entered = True
            return self
        except TimeoutError as error:
            raise UpstreamProtocolViolation("Miora ACP 建链超时") from error
        finally:
            if not entered and self._context is not None:
                context, self._context = self._context, None
                if response is not None:
                    await _finish_shielded(context.__aexit__(None, None, None))
                else:
                    gen = getattr(context, "gen", None)
                    if gen is not None:
                        await _finish_shielded(gen.aclose())

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        # ASGI scope / asyncio.timeout / TaskGroup 会重复取消 await；必须屏蔽取消
        # 完成本地流关闭（归还 httpcore 连接池槽位），避免长期运行后耗尽 PoolTimeout。
        context, self._context = self._context, None

        async def _cleanup() -> None:
            try:
                if self._reader is not None:
                    self._reader.cancel()
                    with suppress(asyncio.CancelledError):
                        await self._reader
            finally:
                if context is not None:
                    await context.__aexit__(exc_type, exc, traceback)
            if "Acp-Connection-Id" in self.headers:
                with suppress(httpx.HTTPError):
                    await self.control_client.delete(
                        self.endpoint, headers=self.headers, timeout=5
                    )

        await _finish_shielded(_cleanup())

    async def _read(self, response: httpx.Response) -> None:
        try:
            async for frame in jsonrpc_frames(response):
                await self._publish(_WireFrame(frame, "get"))
            await self._queue.put(UpstreamProtocolViolation("Miora ACP 通知流提前结束"))
        except Exception as error:
            await self._queue.put(error)

    async def _publish(self, frame: dict) -> None:
        # session/load 等准备期快照不供 API 消费。丢掉无id噪声，保留GET控制结果及
        # 服务端回调；prompt阶段按原顺序保留全部通知，慢客户端会反压两条流。
        if "id" in frame or self._active_method == "session/prompt":
            await self._queue.put(frame)

    async def _post(self, request: dict) -> None:
        await _run_cancel_once(self._post_once(request))

    async def _post_once(self, request: dict) -> None:
        expects_result = "id" in request and "method" in request
        is_callback_reply = "id" in request and not expects_result
        client = self.post_client if expects_result else self.control_client
        context = client.stream(
            "POST",
            self.endpoint,
            headers={**self.headers, "Accept": "application/json, text/event-stream"},
            json=request,
        )
        response = None
        try:
            response = await context.__aenter__()
            if response.status_code >= 400:
                body = await read_body_bounded(response)
                raise AcpHTTPError(
                    response.status_code,
                    body,
                    **retry_hints(response.headers, body=body),
                )
            content_type = response.headers.get("Content-Type", "")
            if "text/event-stream" in content_type:
                received_result = False
                try:
                    async with aclosing(jsonrpc_frames(response)) as stream_frames:
                        async for frame in stream_frames:
                            _check_callback_ack(frame, is_callback_reply)
                            if (
                                frame.get("id") == request.get("id")
                                and ("result" in frame or "error" in frame)
                            ):
                                received_result = True
                            if expects_result:
                                await self._publish(_WireFrame(frame, "post"))
                except (httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout):
                    # 200 SSE 的 POST 读取中断与缺少终态的 EOF 同义；GET 决定能否恢复。
                    # 已派发的 RPC error 不会消失；非 prompt 控制请求仍上抛原异常。
                    if request.get("method") != "session/prompt":
                        raise
                if request.get("method") == "session/prompt" and not received_result:
                    await self._queue.put(_PromptPostEOF(request["id"]))
            elif "application/json" in content_type:
                raw = await read_body_bounded(response)
                try:
                    frame = json.loads(raw)
                except ValueError as error:
                    raise UpstreamProtocolViolation("Miora ACP 返回了无效 JSON") from error
                if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                    raise UpstreamProtocolViolation("Miora ACP 返回了无效响应")
                _check_callback_ack(frame, is_callback_reply)
                if expects_result:
                    await self._publish(_WireFrame(frame, "post"))
            elif response.status_code != 202:
                raise UpstreamProtocolViolation("Miora ACP 返回了未知响应类型")
        except Exception as error:
            if expects_result:
                await self._queue.put(error)
            else:
                # 回调响应和取消通知的ACK不是新的RPC结果；消费端同步回复回调时
                # 不能往自己正在等待的满队列入队。回复错误由调用者直接处理。
                raise
        finally:
            if response is not None:
                await _finish_shielded(context.__aexit__(None, None, None))
            else:
                gen = getattr(context, "gen", None)
                if gen is not None:
                    await _finish_shielded(gen.aclose())

    async def _reject_request(self, frame: dict) -> None:
        """从不授权云端工具代替客户端执行；未知扩展按 JSON-RPC 拒绝。"""
        response = {"jsonrpc": "2.0", "id": frame["id"]}
        if frame["method"] == "session/request_permission":
            response["result"] = {"outcome": {"outcome": "cancelled"}}
        else:
            # The gateway advertises no filesystem, terminal, or other client callbacks.
            # Never answer those with a successful result meant for a permission request.
            response["error"] = {"code": -32601, "message": "Method not found"}
        await self._post(response)

    async def notify(self, method: str, params: dict) -> None:
        try:
            # 取消是尽力通知，不能让失败请求的清理继续无限占住账号锁。
            async with asyncio.timeout(min(self.timeout, 5)):
                await self._post({"jsonrpc": "2.0", "method": method, "params": params})
        except Exception:  # noqa: BLE001 - 尽力取消：网络/协议失败均不能拖住清理
            pass

    @staticmethod
    def _prompt_progress(frame: dict, session_id: Any) -> bool:
        params = frame.get("params")
        return (frame.get("method") == "session/update" and isinstance(params, dict)
                and params.get("sessionId") == session_id and any(
                    event.kind in (EventKind.CONTENT, EventKind.REASONING)
                    for event in parse_update(frame)))

    async def _observe_late_reply(self, request_id: int, deadline: float) -> None:
        """The refusal is final. Observe one matching RPC without yielding or replying."""
        now = asyncio.get_running_loop().time
        limit = min(deadline, now() + 0.25)
        try:
            async with asyncio.timeout_at(limit):
                # A prefilled queue can be drained without ever suspending.
                while now() < limit:
                    frame = await self._queue.get()
                    if (isinstance(frame, dict) and "method" not in frame
                            and type(frame.get("id")) is int and frame["id"] == request_id
                            and ("error" in frame or "result" in frame)):
                        diagnostics.acp_observe(
                            "late_rpc_reply", dict(frame), method="session/prompt",
                            is_prompt=True, source=getattr(frame, "source", "unknown"), force=True)
                        return
        except TimeoutError:
            pass
        diagnostics.acp_stage("late_rpc_missing")

    async def rpc_frames(self, method: str, params: dict) -> AsyncIterator[
            dict | AcpPermissionDenied]:
        self._next_id += 1
        request_id = self._next_id
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        self._active_method = method
        self.prompt_callback_seen = False
        self.prompt_callback_count = 0
        self.prompt_terminal_source = "unknown"
        self.prompt_stop_reason = "missing"
        task = asyncio.create_task(self._post(request))
        result: dict | None = None
        end_params: dict | None = None
        permission_denied = False
        post_eof = False
        is_prompt = method == "session/prompt"
        session_id = params.get("sessionId")
        now = asyncio.get_running_loop().time
        started = now()
        idle_deadline = started + self.timeout
        hard_deadline = started + (PROMPT_MAX_SECONDS if is_prompt else self.timeout)
        try:
            while True:
                deadline = min(hard_deadline, idle_deadline)
                # 队列已有帧时 get 不一定让出事件循环，不能只依赖定时回调。
                if now() >= deadline:
                    raise TimeoutError
                # 调用方可能在另一 task 拉取下一帧，timeout 不能跨生成器 yield。
                async with asyncio.timeout_at(deadline):
                    frame = await self._queue.get()
                if isinstance(frame, Exception):
                    if permission_denied and isinstance(
                            frame, (httpx.HTTPError, UpstreamHTTPError, UpstreamProtocolViolation)):
                        raise UpstreamIncompleteResponse(_AFTER_DENIAL_INCOMPLETE) from None
                    raise frame
                if isinstance(frame, _PromptPostEOF):
                    if frame.request_id == request_id:
                        post_eof = True
                else:
                    source = getattr(frame, "source", "unknown")
                    if isinstance(frame, _WireFrame):
                        frame = dict(frame)
                    if "method" in frame and "id" in frame:
                        self.prompt_callback_seen = True
                        self.prompt_callback_count += 1
                        if is_prompt and frame["method"] == "session/request_permission":
                            # A failed denial ACK is not permission to replay this submitted turn.
                            try:
                                async with asyncio.timeout_at(min(
                                        deadline, now() + PERMISSION_REPLY_TIMEOUT_SECONDS)):
                                    await self._reject_request(frame)
                            except (httpx.HTTPError, UpstreamHTTPError,
                                    UpstreamProtocolViolation, TimeoutError) as error:
                                logger.warning("Miora ACP permission denial not acknowledged: %s",
                                               type(error).__name__)
                                raise UpstreamIncompleteResponse(
                                    "Miora could not confirm delivery of the cloud-tool denial"
                                ) from None
                            permission_denied = True
                            tool_id = _denied_tool_id(frame, session_id)
                            if tool_id is not None:
                                yield AcpPermissionDenied(tool_id)
                        else:
                            async with asyncio.timeout_at(deadline):
                                await self._reject_request(frame)
                    elif frame.get("id") == request_id:
                        terminal = frame.get("result")
                        # RPC error is authoritative; a conflicting result is not a refusal.
                        reason = (terminal.get("stopReason")
                                  if "error" not in frame and isinstance(terminal, dict) else None)
                        diagnostics.acp_observe(
                            "rpc_reply", frame, method=method, is_prompt=is_prompt, source=source,
                            force=(is_prompt and reason == "refusal"))
                        result = frame
                        self.prompt_terminal_source = (
                            "rpc_error" if "error" in frame else "rpc_result")
                        self.prompt_stop_reason = (
                            reason if isinstance(reason, str) and reason in (
                                (*SUCCESS_STOP_REASONS, *_FAILED_STOP_REASONS))
                            else "missing" if reason is None else "unknown")
                        if "error" in frame:
                            fault = frame["error"]
                            code = fault.get("code") if isinstance(fault, dict) else None
                            # Upstream error strings/data may contain request content or secrets.
                            safe_code = (
                                code if type(code) is int and -(2**31) <= code < 2**31 else None
                            )
                            logger.warning("Miora ACP RPC failed: method=%s code=%s",
                                           method, safe_code)
                        if not is_prompt or "error" in frame:
                            yield frame
                            return
                    elif "id" not in frame:
                        # 迟到的上一轮 RPC 响应不是当前轮的内容或终态。
                        if is_prompt:
                            diagnostics.acp_observe_notification(
                                frame.get("method"), frame.get("params"), session_id=session_id)
                        if is_prompt and self._prompt_progress(frame, session_id):
                            idle_deadline = now() + self.timeout
                        if is_prompt and frame.get("method") == "session/endTurn":
                            candidate = frame.get("params")
                            if (isinstance(candidate, dict)
                                    and candidate.get("sessionId") == session_id):
                                reason = candidate.get("stopReason")
                                diagnostics.acp_observe(
                                    "end_turn", candidate, method="session/endTurn",
                                    is_prompt=True, source=source, force=(reason == "refusal"))
                                end_params = candidate
                                self.prompt_terminal_source = f"{source}_end_turn"
                                self.prompt_stop_reason = (
                                    reason if isinstance(reason, str) and reason in (
                                        (*SUCCESS_STOP_REASONS, *_FAILED_STOP_REASONS))
                                    else "missing" if reason is None else "unknown")
                                if reason is not None and reason not in SUCCESS_STOP_REASONS:
                                    # Never let a later RPC change this terminal decision.
                                    if reason == "refusal" and result is None:
                                        await self._observe_late_reply(request_id, deadline)
                                    label = reason if reason in _FAILED_STOP_REASONS else "unknown"
                                    logger.warning("Miora ACP turn failed: stop_reason=%s", label)
                                    is_refusal = (
                                        not self.prompt_callback_seen and reason == "refusal"
                                    )
                                    raise UpstreamIncompleteResponse(
                                        "Miora ACP 对话未成功结束",
                                        may_be_credit_exhausted=is_refusal,
                                        retryable_before_output=is_refusal,
                                        stop_reason=label,
                                    )
                        yield frame
                # GET endTurn 是内容已全部送达的栅栏；POST result 先到也不丢尾帧。
                if result is not None and end_params is not None:
                    # An empty RPC acknowledgement carries no stop reason. Use the
                    # explicit successful endTurn without replacing any RPC decision.
                    reason = end_params.get("stopReason")
                    if result.get("result") == {} and reason in SUCCESS_STOP_REASONS:
                        result = {**result, "result": {"stopReason": reason}}
                    yield result
                    return
                if (post_eof and end_params is not None and self._queue.empty()):
                    # 与网页客户端相同：POST 断尾可由完整、成功的 GET endTurn 收尾。
                    # 先消费已有队列，确保不吞掉已抵达的 RPC error。
                    reason = end_params.get("stopReason")
                    if reason is None:
                        logger.warning("Miora ACP turn failed: stop_reason=missing")
                        raise UpstreamIncompleteResponse("Miora ACP 对话未成功结束")
                    yield {"jsonrpc": "2.0", "id": request_id,
                           "result": {"stopReason": reason}}
                    return
        except TimeoutError as error:
            logger.warning("Miora ACP RPC timed out: method=%s elapsed=%.1fs",
                           method, now() - started)
            if permission_denied:
                raise UpstreamIncompleteResponse(_AFTER_DENIAL_INCOMPLETE) from None
            raise UpstreamProtocolViolation("Miora ACP 请求超时") from error
        finally:
            self._active_method = ""
            if (not is_prompt and result is not None
                    and "error" not in result and not task.done()):
                # 控制 RPC 的结果常先于 POST 202 抵达 GET 流：给短暂宽限让 202
                # 自然落完归还空闲连接，避免在 send/aclose 边界硬取消导致连接池耗尽。
                with CancelScope(shield=True), suppress(asyncio.CancelledError):
                    await _wait({task}, timeout=POST_CLOSE_GRACE_SECONDS)
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await _finish_shielded(task)

    async def call(self, method: str, params: dict) -> dict:
        result: dict | None = None
        async with aclosing(self.rpc_frames(method, params)) as frames:
            async for frame in frames:
                # Control RPCs never report prompt permission denials.
                assert isinstance(frame, dict)
                if "error" in frame:
                    raise UpstreamProtocolViolation("Miora ACP 控制请求失败")
                value = frame.get("result")
                if isinstance(value, dict):
                    result = value
        if result is not None:
            return result
        # rpc_frames 只会返回包含 result/error 的终态；按协议约束不可达。
        raise UpstreamProtocolViolation("Miora ACP 控制请求缺少结果")
