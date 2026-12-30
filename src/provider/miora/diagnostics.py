"""Optional size and shape comparison. Never persist client text or fingerprints."""

import logging
import os
import time
from typing import Any

from ...compat.openai.request import MAX_OUTPUT_TOKENS
from ...request_context import get_api_key_id
from .events import SUCCESS_STOP_REASONS
from .tools import output_budget

logger = logging.getLogger(__name__)
_MAX_DEADLINE = time.time() + 24 * 3600


def enabled() -> bool:
    key_id = os.getenv("MIORA_DIAGNOSTIC_KEY_ID")
    if not key_id or key_id == "*" or key_id != get_api_key_id():
        return False
    try:
        deadline = int(os.getenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", ""))
    except ValueError:
        return False
    return time.time() < deadline <= _MAX_DEADLINE


def _limit(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is int and 0 <= value <= MAX_OUTPUT_TOKENS:
        return str(value)
    return "other"


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", errors="surrogatepass"))


def log_shape(payload: dict, *, body_bytes: int = 0, prompt: list[dict] | None = None) -> None:
    """Called only for the selected key. ACP sizes count text, excluding binary media."""
    messages = payload.get("messages", [])
    repeats = 0
    previous = None
    history = []
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "user" and message == previous:
            repeats += 1
        previous = message
        if role == "assistant" and "reasoning_content" in message:
            value = message["reasoning_content"]
            kind = "null" if value is None else "other"
            if isinstance(value, str):
                kind = f"str/{len(value)}/{_bytes(value)}"
            history.append(f"{index}:{kind}")
    limits = [_limit(payload[k]) if k in payload else "absent"
              for k in ("max_tokens", "max_completion_tokens", "maxTokens")]
    tools = payload.get("tools")
    logger.info(
        "Miora comparison: stage=%s bytes=%d legacy=%s completion=%s camel=%s "
        "budget=%s messages=%d tools=%d repeated_users=%d history_count=%d history=%s",
        "ingress" if prompt is None else "acp_text",
        body_bytes if prompt is None else sum(_bytes(p.get("text", "")) for p in prompt),
        *limits, _limit(output_budget(payload)), len(messages),
        len(tools) if isinstance(tools, list) else 0, repeats, len(history),
        ",".join(history[-8:]),
    )


_ACP_MISSING = object()
_ACP_META_KEYS = frozenset(("refusalReason", "reason", "stopReason", "stopDetail",
                            "category", "errorType", "errorCode", "code", "type",
                            "status", "source", "usage", "quota", "model", "provider",
                            "retryable", "traceId", "requestId", "sessionId", "details",
                            "message", "error", "info", "warnings", "claudeCode", "miora",
                            "codebuddy.ai", "codebuddy.ai/finishReason", "timestamp",
                            "traceparent"))
_ACP_STAGES = ("prepare", "connect", "initialize", "set_model", "prompt", "stack_exit",
               "late_rpc_missing")
_ACP_EVENTS = ("rpc_reply", "late_rpc_reply", "end_turn", "notification")
_ACP_METHODS = (
    "initialize", "session/new", "session/load", "session/set_model",
    "session/set_mode", "session/prompt", "session/endTurn", "session/update",
)
_ACP_REASONS = (*SUCCESS_STOP_REASONS, "max_turn_requests", "refusal", "cancelled",
                "canceled", "error", "failed")
_ACP_TYPES = (
    "invalid_request", "invalid_params", "internal_error", "refusal", "quota_exceeded",
    "insufficient_quota", "authentication_error", "invalid_api_key", "unauthorized",
    "permission_denied", "forbidden", "rate_limit_error", "rate_limit_exceeded",
    "rate_limited", "runtime_error",
)
_ACP_FINISH_REASONS = (
    "stop", "refusal", "content_filter", "length", "tool_calls",
    "max_tokens", "error", "cancelled", "canceled",
)
_ACP_NESTED_META_KEYS = frozenset((
    "requestId", "conversationRequestId", "lfConvId", "lfConvReqId",
    "sandboxEpoch", "uuid", "phase", "status", "mode", "offset",
    "parentToolUseId", "isFinalStop", "finishReason", "refusalReason",
    "reason", "stopReason", "stopDetail", "category", "errorType",
    "errorCode", "code", "type", "message", "error",
    "availableModels", "telemetryClientInfo",
))


def _acp_dict(value: Any) -> dict:
    return value if type(value) is dict else {}


def _acp_label(value: Any, allowed: tuple[str, ...]) -> str:
    if value is _ACP_MISSING:
        return "absent"
    return value if type(value) is str and value in allowed else "other"


def _acp_meta_keys(meta: dict) -> str:
    """Return only safe top-level ACP _meta key names, never their values."""
    safe = sorted({key for key in meta if type(key) is str and key in _ACP_META_KEYS})
    filtered = len(safe) != len(meta)
    if len(safe) > 12:
        safe = safe[:12]
        filtered = True
    if filtered:
        safe.append("other")
    return ",".join(safe) if safe else "absent"


def _acp_nested_meta_keys(meta: dict) -> str:
    """Return only safe nested CodeBuddy _meta key names, never their values."""
    nested = _acp_dict(meta.get("codebuddy.ai"))
    safe = sorted({key for key in nested
                   if type(key) is str and key in _ACP_NESTED_META_KEYS})
    filtered = len(safe) != len(nested)
    if len(safe) > 12:
        safe = safe[:12]
        filtered = True
    if filtered:
        safe.append("other")
    return ",".join(safe) if safe else "absent"


def _acp_code(value: Any) -> int | str:
    if value is _ACP_MISSING:
        return "absent"
    return value if type(value) is int and -(2**31) <= value < 2**31 else "other"


def acp_stage(stage: str) -> None:
    try:
        if enabled():
            logger.info("miora.acp stage=%s", _acp_label(stage, _ACP_STAGES))
    except Exception:
        # Diagnostics must not replace an application or cleanup exception.
        pass


def acp_observe(event: str, payload: Any, *, method: Any = _ACP_MISSING,
                is_prompt: bool = False, source: str = "unknown", force: bool = False) -> None:
    try:
        if not force and not enabled():
            return
        kind = _acp_label(event, _ACP_EVENTS)
        root = _acp_dict(payload)
        body = _acp_dict(root.get("result")) if kind in ("rpc_reply", "late_rpc_reply") else root
        raw_error = root.get("error", body.get("error", _ACP_MISSING))
        err = _acp_dict(raw_error)
        data = _acp_dict(err.get("data"))
        meta = {}
        for container in (body, root, err, data):
            candidate = _acp_dict(container.get("_meta"))
            if candidate:
                meta = candidate
                break
        nested = _acp_dict(meta.get("codebuddy.ai"))
        finish_reason = meta.get("codebuddy.ai/finishReason", _ACP_MISSING)
        if finish_reason is _ACP_MISSING:
            finish_reason = nested.get("finishReason", _ACP_MISSING)
        reason = _ACP_MISSING
        for key in ("refusalReason", "reason", "stopReason", "stopDetail", "category",
                    "errorType", "codebuddy.ai/finishReason"):
            if key in meta:
                reason = meta[key]
                break
        if reason is _ACP_MISSING:
            for key in ("refusalReason", "reason", "stopReason", "stopDetail", "category",
                        "errorType", "finishReason"):
                if key in nested:
                    reason = nested[key]
                    break
        logger.info(
            "miora.acp event=%s method=%s prompt=%s result=%s error=%s "
            "stop=%s code=%s type=%s data=%s message=%s "
            "errorCode=%s errorType=%s meta=%s source=%s "
            "metaReason=%s metaKeys=%s finishReason=%s nestedMetaKeys=%s "
            "dataCode=%s dataType=%s",
            kind, _acp_label(method, _ACP_METHODS), is_prompt is True,
            "result" in root, raw_error is not _ACP_MISSING,
            _acp_label(body.get("stopReason", root.get("stopReason", _ACP_MISSING)),
                       _ACP_REASONS),
            _acp_code(err.get("code", _ACP_MISSING)),
            _acp_label(err.get("type", _ACP_MISSING), _ACP_TYPES),
            "data" in err, "message" in err,
            _acp_code(root.get("errorCode", body.get("errorCode", _ACP_MISSING))),
            _acp_label(root.get("errorType", body.get("errorType", _ACP_MISSING)),
                       _ACP_TYPES),
            "_meta" in root or "_meta" in body or "_meta" in err or "_meta" in data,
            _acp_label(source, ("get", "post", "unknown")),
            _acp_label(reason, _ACP_TYPES + _ACP_REASONS + _ACP_FINISH_REASONS),
            _acp_meta_keys(meta),
            _acp_label(finish_reason, _ACP_FINISH_REASONS),
            _acp_nested_meta_keys(meta),
            _acp_code(data.get("code", _ACP_MISSING)),
            _acp_label(data.get("type", _ACP_MISSING), _ACP_TYPES),
        )
    except Exception:
        # Never log an exception, raw frame, or fallback representation.
        pass


def acp_observe_notification(method: Any, params: Any, *, session_id: Any) -> None:
    """Observe only exceptional notifications for the current prompt."""
    if type(method) is not str or method == "session/endTurn" or type(params) is not dict:
        return
    if type(session_id) is not str or not session_id or params.get("sessionId") != session_id:
        return
    explicit_error = any(key in params for key in ("error", "errorCode", "errorType"))
    unusual_stop = ("stopReason" in params and params["stopReason"] not in
                    (*SUCCESS_STOP_REASONS, "max_turn_requests"))
    if explicit_error or unusual_stop:
        acp_observe("notification", params, method=method, is_prompt=True)
