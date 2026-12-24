"""小浣熊 SSE → 中立事件映射 + 错误分类。

协议是标准 OpenAI 流式（`data: {chat.completion.chunk}`、`data: [DONE]`），
共享 `provider/openai_chunk.py` 的解析原语即可。实测补充（2026-11-04）：

* 正文 `delta.content`，思考 `delta.reasoning_content`（`sn-glm-5-3` 实测），
  同一帧可能同时带正文与 `finish_reason` → 用 `openai_events`；
* `usage` 只在带了 `stream_options.include_usage` 的末帧出现（没有就完全没有）；
* 每个 chunk 都带 `model` 回显——本渠道用它防「未知模型静默回落默认模型」；
* 错误信封是 `{"error": {"code": "...", "message": "..."}}`，`code` 是**字符串**
  （`user_model_rate_limited`），不是数字。

分类口径（都有真机证据）：

| 现象 | 分类 | 理由 |
|---|---|---|
| 401 / 403 + 身份校验失败 | `DEAD` | 会话 JWT 过期或被撤销，只能重新登录后重贴 |
| 402 / 余额不足（points、积分、insufficient、balance） | `CREDIT` | 等次日积分发放，不是凭证坏了 |
| 429 + `user_model_rate_limited` | `CONCURRENCY` | 账号×模型频率窗口：中位恢复 25min，封顶 30min |
| 429 其他 | `SOFT` | 账号级短限流 |
| 400 / 404 / 422 | `INVALID` | 请求或模型名不对，换号无用 |
| 5xx | `OTHER` | 上游故障，累计 3 次冷却 |
"""

from __future__ import annotations

from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,  # noqa: F401 - 测试经本模块访问
    Usage,
    body_text,
    business_codes,
)
from ..openai_chunk import openai_events, usage_from_openai

#: 账号级风控业务码（只认 `"code": N` 键值形态，避免正文回显误判）：200108 / 200109。
_RISK_CONTROL_CODES = frozenset({200108, 200109})
_RISK_CONTROL_PHRASES = ("存在异常调用", "检测到异常调用", "非官方客户端")
#: 200108 实测恢复中位 6.5h，raise 时附 12h retry_at（200109 走调度器 3h 下界）。
RISK_CONTROL_RETRY_HINT_SECONDS = 12 * 3600
#: 429 频率限流标记（不含宽泛 "rate_limit"，防止误吞带 type=rate_limit_error 的风控码）。
_RATE_LIMIT_MARKERS = ("user_model_rate_limited", "请求频率超限")
#: 身份校验失败强英文标记：命中即 DEAD。
_IDENTITY_MARKERS = ("identity could not be verified", "invalid token",
                     "unauthorized", "token authentication failed")
#: 中文身份失效文案：语义较宽，仅叠加 HTTP 401/403 鉴权上下文才判 DEAD（COD-312）。
_IDENTITY_PHRASES = ("登录态已失效", "凭证已失效", "请重新登录")
#: 登录态/凭证失效业务码（只认 `"code": N` 键值形态）。
_SESSION_DEAD_CODES = frozenset({200009})
#: 火山引擎 WAF / 边缘拦截特征（空体 403 或经客户端标注的 WAF 诊断文案）。
_WAF_BLOCK_MARKERS = ("waf/edge blocked", "x-tt-system-error")
#: 额度/积分耗尽业务码与文案。
_CREDIT_CODES = frozenset({1000007})
_CREDIT_MARKERS = ("insufficient", "balance", "points", "积分", "余额")


def parse_frame(frame: SSEFrame) -> list[Event]:
    """一帧 → 若干中立事件（空帧 / `[DONE]` → 空表）。"""
    return openai_events(frame, "Raccoon",
                         reasoning_keys=("reasoning_content", "reasoning"),
                         error_event=_error_event, usage=_usage)


def error_body(code: str, message: Any) -> str:
    """流内信封 → 分类用的文本：数字业务码包成 `{"code": N}` 供 business_codes 识别。"""
    literal = str(code or "").strip()
    if literal.isdigit():
        return f'{{"code": {literal}}} ' + (
            str(message) if message is not None else "")
    return literal + " " + (str(message) if message is not None else "")


def _error_event(error: dict[str, Any]) -> Event:
    code = error.get("code")
    message = error.get("message")
    return Event(
        kind=EventKind.ERROR,
        error_message=str(message) if message is not None else "",
        error_kind=classify_error(body=error_body(str(code or ""), message)),
    )


def _usage(raw: dict[str, Any]) -> Usage:
    return usage_from_openai(raw)


def _lower(body: bytes | str) -> str:
    if isinstance(body, bytes):
        return body_text(body)
    return body.lower()


def _is_identity_failure(text: str, status: int | None = None) -> bool:
    """身份/凭证失效判定：英文强标记直接命中；中文文案仅在 401/403 鉴权路径命中。"""
    if any(marker in text for marker in _IDENTITY_MARKERS):
        return True
    return status in (401, 403) and any(phrase in text for phrase in _IDENTITY_PHRASES)


def _is_risk_control(text: str, status: int | None = None) -> bool:
    """账号级风控：200108 / 200109 业务码，或 200/403/429 上的风控文案。"""
    if business_codes(text) & _RISK_CONTROL_CODES:
        return True
    if status is not None and status not in (200, 403, 429):
        return False
    return any(phrase in text for phrase in _RISK_CONTROL_PHRASES)


def risk_control_retry_at(body: bytes | str, now: int) -> int | None:
    """200108 补 12h 恢复时刻；200109 与其余返回 None（由调度器 3h 下界兜底）。"""
    if 200108 not in business_codes(_lower(body)):
        return None
    return now + RISK_CONTROL_RETRY_HINT_SECONDS


def classify_error(body: bytes | str) -> ErrKind:
    """流内错误信封 → 分类。"""
    text = _lower(body)
    codes = business_codes(text)
    if codes & _SESSION_DEAD_CODES or _is_identity_failure(text):
        return ErrKind.DEAD
    if _is_risk_control(text):
        return ErrKind.RESTRICTED
    if any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return ErrKind.CONCURRENCY
    if codes & _CREDIT_CODES or any(marker in text for marker in _CREDIT_MARKERS):
        return ErrKind.CREDIT
    return ErrKind.OTHER


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码 + 响应体 → 分类（风控先于 429，200009/1000007 精准归类）。"""
    text = _lower(body)
    codes = business_codes(text)
    if codes & _SESSION_DEAD_CODES:
        return ErrKind.DEAD
    if _is_risk_control(text, status):
        return ErrKind.RESTRICTED
    if status in (401, 403):
        if status == 401 or _is_identity_failure(text, status):
            return ErrKind.DEAD
        if not text.strip() or any(marker in text for marker in _WAF_BLOCK_MARKERS):
            return ErrKind.OTHER
        return ErrKind.REQUEST
    if status == 402 or codes & _CREDIT_CODES:
        return ErrKind.CREDIT
    if status == 429:
        if any(marker in text for marker in _RATE_LIMIT_MARKERS):
            return ErrKind.CONCURRENCY
        return ErrKind.SOFT
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status in (502, 503, 504):
        return ErrKind.OTHER
    return ErrKind.OTHER