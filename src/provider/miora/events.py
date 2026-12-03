"""Miora ACP 通知转中立事件；云端工具执行事件不冒充客户端工具请求。"""

from __future__ import annotations

from typing import Any

from ..base import ErrKind, Event, EventKind, Usage

NORMAL_STOP_REASONS = ("end_turn", "stop")
LENGTH_STOP_REASONS = ("max_tokens", "length")
SUCCESS_STOP_REASONS = NORMAL_STOP_REASONS + LENGTH_STOP_REASONS
_MAX_TOKEN_COUNT = 2**63 - 1  # SQLite INTEGER limit.


_FROZEN_MARKERS = ("11006", "账号已被冻结", "account is frozen", "account frozen")


def is_frozen_body(body: bytes) -> bool:
    text = body.decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _FROZEN_MARKERS)


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """长登录票失效、短运行时票、额度与模型权限由调用路径进一步分流。"""
    text = body.decode("utf-8", errors="replace").lower()
    if status == 401 or is_frozen_body(body):
        return ErrKind.DEAD
    if status == 429:
        return ErrKind.SOFT
    if status == 402 or any(
        word in text for word in ("insufficient credit", "credit exhausted", "积分不足", "余额不足")
    ):
        return ErrKind.CREDIT
    if any(word in text for word in ("model not found", "model not available", "模型不存在")):
        return ErrKind.BLOCKED
    if status == 403:
        return ErrKind.SOFT
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if 500 <= status < 600:
        return ErrKind.SOFT
    return ErrKind.OTHER


def _number(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Range comparison rejects negative values, infinities and NaN without converting
    # oversized Python ints to float (which can raise OverflowError).
    return int(value) if 0 <= value <= _MAX_TOKEN_COUNT else None


def _token_count(raw: dict, primary: str, alias: str) -> int | None:
    value = _number(raw.get(primary))
    return _number(raw.get(alias)) if value is None else value


def _usage(update: dict) -> Usage | None:
    """保留有效的显式 token 计数；上下文 used/size 不冒充输出量。"""
    nested = update.get("usage")
    raw = nested if isinstance(nested, dict) else update
    prompt = _token_count(raw, "inputTokens", "input_tokens")
    completion = _token_count(raw, "outputTokens", "output_tokens")
    if prompt is None and completion is None:
        return None
    return Usage(
        input_tokens=prompt,
        output_tokens=completion,
        cached_tokens=_token_count(raw, "cachedReadTokens", "cache_read_input_tokens"),
        reasoning_tokens=_token_count(raw, "reasoningTokens", "reasoning_tokens"),
    )


def parse_update(frame: Any) -> list[Event]:
    if not isinstance(frame, dict):
        return []
    if "error" in frame:
        return [
            Event(
                kind=EventKind.ERROR,
                error_message="Miora ACP 请求失败",
                error_kind=ErrKind.UPSTREAM_PROTOCOL,
            )
        ]
    result = frame.get("result")
    if isinstance(result, dict) and "stopReason" in result:
        reason = result["stopReason"]
        # 客户端主动取消由异步生成器取消处理；收到上游 cancelled 终态时
        # 本次回答并未正常完成，不能将部分输出伪装为成功的 stop。
        if reason in NORMAL_STOP_REASONS:
            return [Event(kind=EventKind.FINISH, finish_reason="stop")]
        if reason in LENGTH_STOP_REASONS:
            return [Event(kind=EventKind.FINISH, finish_reason="length")]
        return [
            Event(
                kind=EventKind.ERROR,
                error_message="Miora 对话异常结束",
                error_kind=ErrKind.UPSTREAM_PROTOCOL,
            )
        ]
    params = frame.get("params")
    if frame.get("method") != "session/update" or not isinstance(params, dict):
        return []
    meta = params.get("_meta")
    namespace = meta.get("codebuddy.ai") if isinstance(meta, dict) else None
    if isinstance(namespace, dict) and (
        namespace.get("mode") == "history" or namespace.get("parentToolUseId")
    ):
        return []
    update = params.get("update")
    if not isinstance(update, dict):
        return []
    kind = update.get("sessionUpdate")
    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else None
        if isinstance(text, str) and text:
            event_kind = EventKind.CONTENT if kind == "agent_message_chunk" else EventKind.REASONING
            return [Event(kind=event_kind, content=text)]
    elif kind == "usage_update":
        usage = _usage(update)
        if usage is not None:
            return [Event(kind=EventKind.USAGE, usage=usage)]
    return []
