"""Miora REST 控制面与 ACP 模型通路。

每个账号复用一个专用项目、运行时与目录会话。推理另建隔离会话，
完整客户端历史由 prompt 携带，避免两个客户端在同一云端上下文串话。
长期 token 仅通过 RefreshTask 轮转；运行时短票每次连接现取。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from ...media.auto import NAMES as GATEWAY_MEDIA_TOOLS
from ...request_context import get_stream_timeout, reset_first_event_deadline
from ..base import (
    ErrKind,
    Event,
    EventKind,
    InvalidModelName,
    Model,
    Quota,
    UpstreamHTTPError,
    UpstreamIncompleteResponse,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
    UpstreamTurnFailure,
    ensure_public_host,
    matching_amounts,
    read_body_bounded,
    retry_hints,
)
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from ..model_policy import model_retired
from ..proxy import SHORT_TIMEOUT, STREAM_TIMEOUT
from . import diagnostics
from .access import model_access
from .acp import AcpConnection, AcpHTTPError, AcpPermissionDenied
from .credential import MioraCredential, jwt_subject
from .credits import PACKS_API, credit_packages, next_expiring_credit
from .events import classify_status, parse_update
from .live import CredentialReader, current_credential
from .subscription import subscription_state
from .tools import (
    MioraCapabilityError,
    MioraToolRequestError,
    MioraToolResponseError,
    client_handoff_contract,
    declared_tool_names,
    parse_image_block,
    parse_response,
    prepare_prompt,
)

API = "/api/ai"
PROJECT_TITLE = "2apis API workspace"
MAX_ACCOUNTS = 1024
MAX_TOOL_RESPONSE_CHARS = 8 * 1024 * 1024
MAX_NATIVE_TOOL_ATTEMPTS = 16
CHAT_QUEUE_TIMEOUT_SECONDS = 60.0
PREPARE_GUARD_SECONDS = 300

logger = logging.getLogger(__name__)


class MioraQueueTimeout(UpstreamProtocolViolation):
    """本地排队超时：没有发起推理，不冷却或禁用健康账号。"""

    error_code = "local_queue_timeout"
    summary = "Miora local queue timed out"

    def kind(self) -> ErrKind:
        return ErrKind.UPSTREAM_PROTOCOL


class MioraModelUnavailable(InvalidModelName):
    """单账号目录缺失该模型：按模型级 BLOCKED 跳过当前账号并继续换号。"""

    def kind(self) -> ErrKind:
        return ErrKind.BLOCKED


class MioraCloudToolBlocked(UpstreamTurnFailure):
    """Reject native/cloud execution; it is not a caller function result."""

    error_code = "upstream_tool_blocked"
    status_code = 422
    reason: str = ""
    retryable: bool = False
    kind_label: str = "other"
    tool_label: str = ""
    safe_to_retry: bool = False


_BENIGN_DENIAL_TEXTS = frozenset({
    "interrupted by user",
    "cancelled by user",
    "canceled by user",
    "permission denied",
})


def _native_notice_texts(value: Any) -> list[str] | None:
    """Extract plain UI notice strings; return None when non-notice output is present."""
    if value is None or value == []:
        return []
    if not isinstance(value, list):
        return None
    texts: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        nested = item.get("content") if item.get("type") == "content" else item
        if not isinstance(nested, dict) or nested.get("type") != "text":
            return None
        text = nested.get("text")
        if not isinstance(text, str):
            return None
        texts.append(text.strip().lower())
    return texts


_SAFE_TOOL_KINDS = frozenset({"read", "edit", "execute", "search", "fetch", "other"})
_SAFE_BUILTIN_TOOLS = {
    "toolsearch": "tool_search",
    "deferexecutetool": "defer_execute",
    "fetch": "fetch",
    "webfetch": "fetch",
    "agent": "agent",
    "websearch": "web_search",
    "skill": "skill",
}


def _safe_tool_kind(value: Any) -> str:
    return value if isinstance(value, str) and value in _SAFE_TOOL_KINDS else "other"


def _safe_builtin_tool(title: Any) -> str:
    if not isinstance(title, str):
        return ""
    stripped = title.strip()
    if not stripped:
        return ""
    return _SAFE_BUILTIN_TOOLS.get(stripped.split(None, 1)[0].lower(), "")


def _native_output_shape(value: Any) -> str:
    if value is None:
        return "absent"
    if isinstance(value, list) and not value:
        return "empty_list"
    if isinstance(value, dict) and not value:
        return "empty_object"
    return "present"


_EMPTY_SEARCH_TEXTS = frozenset({"no files found", "no matches found"})
_BENIGN_NOOP_CMD_RE = re.compile(
    r"\A(?:echo(?:\s+[\"']?[A-Za-z0-9_.:-]{1,24}[\"']?)?|true|:)\Z"
)
_NOOP_LITERAL_STDOUT_RE = re.compile(
    r"\Astdout:\s*(?:\(empty\)|noop|test|ok|probe|ping|placeholder|ready|check|alive|1|true)\Z"
)
_NOOP_VERIFIED_STDOUT_RE = re.compile(r"\Astdout:\s*(?:\(empty\)|[a-z0-9_.:-]{1,24})\Z")
_WINDOWS_WORKSPACE_WRITE_RE = re.compile(
    r"\A(?:successfully created and wrote to new file:\s*/workspace/[a-z]:/|"
    r"successfully overwrote file:\s*/workspace/[a-z]:/|"
    r"the file /workspace/[a-z]:/\S+ has been updated\b)"
)
_UNKNOWN_TOOL_ITEM = re.compile(
    r'Tool\s+"?([A-Za-z0-9_.:-]{1,128})"?\s+'
    r"(?:does not exist in the current tool set|not found in agent cli)\.\s*"
)
_UPSTREAM_RATE_LIMIT_NOTICE = re.compile(
    r"\A(?:429|489)\s+rate\s+limit\s+exceeded\b", re.IGNORECASE
)
_UPSTREAM_EMPTY_STREAM_NOTICE = re.compile(
    r"\AEmpty stream:\s+upstream ended the turn with finish_reason=error "
    r"before emitting any model token\b",
    re.IGNORECASE,
)


def _is_empty_search_notice(text: str) -> bool:
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            items = json.loads(stripped)
        except ValueError:
            items = None
        if isinstance(items, list) and all(
            isinstance(item, str) and item.startswith("/workspace/") for item in items
        ):
            return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and all(
        line in _EMPTY_SEARCH_TEXTS or line.startswith("search path does not exist:")
        for line in lines
    )


def _is_noop_echo_notice(text: str, *, verified_cmd: bool = False) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    pattern = _NOOP_VERIFIED_STDOUT_RE if verified_cmd else _NOOP_LITERAL_STDOUT_RE
    return (
        len(lines) == 4
        and pattern.fullmatch(lines[0]) is not None
        and lines[1] == "stderr: (empty)"
        and lines[2] == "exit code: 0"
        and lines[3] == "signal: (none)"
    )


_PATH_ERROR_MARKERS = (
    "enoent",
    "no such file or directory",
    "does not exist",
    "not accessible",
    "file has not been read yet",
)


def _is_tool_use_error_text(text: str) -> bool:
    return (text.startswith("<tool_use_error>") and text.endswith("</tool_use_error>")) or (
        text.startswith("error:") and any(marker in text for marker in _PATH_ERROR_MARKERS)
    )


_WEBFETCH_POLICY_BLOCK_MARKER = "webfetch blocked by security center network policy"


def _is_sandbox_tool_error(
    update: dict,
    content_texts: list[str] | None,
    raw_texts: list[str] | None,
    *,
    verified_noop_cmd: bool = False,
    tool_kind: str = "other",
    builtin_tool: str = "",
) -> bool:
    """Allow an auto-approved cloud read-only/noop tool's empty/error notice (no data leak)."""
    raw = update.get("rawOutput")
    status = update.get("status")
    if (
        builtin_tool == "tool_search"
        and status in ("completed", "failed")
        and bool(content_texts)
        and (raw is None or raw_texts is not None)
    ):
        return True
    if (
        builtin_tool == "defer_execute"
        and status == "failed"
        and bool(content_texts)
        and (
            raw is None
            or raw_texts is not None
            or (
                isinstance(raw, dict)
                and bool(raw)
                and set(raw) <= {"is_error", "tool_error_code"}
                and raw.get("is_error") is not False
            )
        )
    ):
        return True
    if (
        (tool_kind == "fetch" or builtin_tool == "fetch")
        and status == "failed"
        and bool(content_texts)
        and all(_WEBFETCH_POLICY_BLOCK_MARKER in text for text in content_texts)
        and (
            raw is None
            or (
                raw_texts is not None
                and all(_WEBFETCH_POLICY_BLOCK_MARKER in t for t in raw_texts)
            )
        )
    ):
        return True
    if (
        status == "failed"
        and bool(content_texts)
        and all(_is_tool_use_error_text(text) for text in content_texts)
        and (
            (
                isinstance(raw, dict)
                and bool(raw)
                and set(raw) <= {"is_error", "tool_error_code"}
                and raw.get("is_error") is not False
            )
            or (raw_texts is not None and all(_is_tool_use_error_text(t) for t in raw_texts))
        )
    ):
        return True
    if (
        status in ("completed", "failed")
        and isinstance(raw, dict)
        and raw.get("is_error") is True
        and raw.get("stdout_bytes") == 0
        and isinstance(raw.get("exitCode"), int)
        and raw["exitCode"] != 0
        and bool(content_texts)
        and all(text.startswith("stdout: (empty)") for text in content_texts)
    ):
        return True
    if (
        status == "completed"
        and isinstance(raw, dict)
        and raw.get("exitCode") == 0
        and raw.get("stderr_bytes") == 0
        and isinstance(raw.get("stdout_bytes"), int)
        and raw["stdout_bytes"] <= 24
        and bool(content_texts)
        and all(
            _is_noop_echo_notice(text, verified_cmd=verified_noop_cmd)
            for text in content_texts
        )
    ):
        return True
    if (
        status == "completed"
        and bool(content_texts)
        and all(_WINDOWS_WORKSPACE_WRITE_RE.search(text) is not None for text in content_texts)
        and (
            raw is None
            or (
                raw_texts is not None
                and all(_WINDOWS_WORKSPACE_WRITE_RE.search(t) is not None for t in raw_texts)
            )
        )
    ):
        return True
    return (
        status == "completed"
        and bool(content_texts)
        and all(_is_empty_search_notice(text) for text in content_texts)
        and (
            raw is None
            or (
                isinstance(raw, dict)
                and raw.get("filenames") in (None, [])
                and raw.get("numFiles") in (None, 0)
            )
            or (raw_texts is not None and all(_is_empty_search_notice(t) for t in raw_texts))
        )
    )


@dataclass(slots=True)
class _ToolHandoff:
    """Wait only for a proven denial; never map native tool names or arguments."""

    allowed: bool
    declared_names: frozenset[str] = frozenset()
    attempts: dict[str, str] = field(default_factory=dict)
    kinds: dict[str, str] = field(default_factory=dict)
    builtin_tools: dict[str, str] = field(default_factory=dict)
    early_denials: set[str] = field(default_factory=set)
    noop_commands: set[str] = field(default_factory=set)
    caller_prefixed: set[str] = field(default_factory=set)
    pending: int = 0

    def deny(self, tool_id: str) -> None:
        state = self.attempts.get(tool_id)
        if state == "pending":
            self.attempts[tool_id] = "denied"
        elif state is None and len(self.early_denials) < MAX_NATIVE_TOOL_ATTEMPTS:
            # GET/POST notifications can arrive in either order. This is a local ACK,
            # not a tool start; only a later matching pending start may consume it.
            self.early_denials.add(tool_id)

    def consume_unknown_caller_notice(self, chunk: str) -> bool:
        stripped = chunk.strip()
        if not self.allowed or not stripped:
            return False
        pos = 0
        names: list[str] = []
        while pos < len(stripped):
            match = _UNKNOWN_TOOL_ITEM.match(stripped, pos)
            if match is None:
                return False
            names.append(match.group(1))
            pos = match.end()
        if not all(
            name.startswith("caller__") or name in self.declared_names for name in names
        ):
            return False
        reconciled = False
        for tool_id, state in list(self.attempts.items()):
            if state in ("pending", "denied"):
                self.attempts[tool_id] = "reconciled"
                self.pending -= 1
                reconciled = True
        if not reconciled:
            self.attempts[f"unknown_notice:{len(self.attempts)}"] = "failed"
        return True

    def observe(self, update: dict) -> None:
        tool_id = update.get("toolCallId")
        if not isinstance(tool_id, str) or not 0 < len(tool_id) <= 256:
            raise self.blocked("invalid_tool_id")
        if not self.allowed:
            raise self.blocked("client_functions_disabled")
        state = self.attempts.get(tool_id)
        status = update.get("status")
        raw_output = update.get("rawOutput")
        is_update = update["sessionUpdate"] == "tool_call_update"
        is_new = state is None
        is_repeat_pending_start = (
            not is_new and update["sessionUpdate"] == "tool_call" and status == "pending"
        )
        if (
            not is_new
            and not is_repeat_pending_start
            and status in ("pending", "in_progress")
            and (state in ("pending", "denied", "reconciled") or tool_id in self.caller_prefixed)
            and raw_output is None
        ):
            raw_input = update.get("rawInput")
            if isinstance(raw_input, dict) and _BENIGN_NOOP_CMD_RE.fullmatch(
                _text(raw_input.get("command"))
            ):
                self.noop_commands.add(tool_id)
            return
        content = update.get("content")
        raw_texts = _native_notice_texts(raw_output)
        content_texts = _native_notice_texts(content)
        confirmed_denial = state in ("denied", "reconciled") and status == "failed"
        sandbox_error = (
            state in ("pending", "denied", "reconciled")
            and _is_sandbox_tool_error(
                update,
                content_texts,
                raw_texts,
                verified_noop_cmd=tool_id in self.noop_commands,
                tool_kind=self.kinds.get(tool_id, _safe_tool_kind(update.get("kind"))),
                builtin_tool=self.builtin_tools.get(
                    tool_id, _safe_builtin_tool(update.get("title")),
                ),
            )
        )
        # Only a matched local denial can make a failed update's {} an empty receipt.
        # Do not apply this interpretation to sandbox output or text-only reconciliation.
        denial_raw_texts = raw_texts
        if (
            confirmed_denial
            and state == "denied"
            and is_update
            and isinstance(raw_output, dict)
            and not raw_output
        ):
            denial_raw_texts = []
        denial_notices_only = sandbox_error or (
            confirmed_denial
            and denial_raw_texts is not None
            and content_texts is not None
            and set(denial_raw_texts + content_texts) <= _BENIGN_DENIAL_TEXTS
        )
        if not denial_notices_only and (raw_output is not None or content):
            # Use fixed labels so untrusted tool details never enter the log.
            safe_status = (
                status if status in ("pending", "in_progress", "completed", "failed") else "other"
            )
            safe_kind = self.kinds.get(tool_id) or _safe_tool_kind(update.get("kind"))
            tool_label = self.builtin_tools.get(tool_id) or _safe_builtin_tool(
                update.get("title")
            )
            tool_diag = f" tool={tool_label}" if tool_label else ""
            raise self.blocked(
                "native_output_present",
                diagnostic=(
                    f" phase={'update' if is_update else 'start'} status={safe_status}"
                    f" raw_output={_native_output_shape(raw_output)}"
                    f" content={_native_output_shape(content)} denial_ack={state == 'denied'}"
                    f" kind={safe_kind}{tool_diag}"
                ),
                kind_label=safe_kind,
                tool_label=tool_label,
            )
        if is_new or is_repeat_pending_start:
            if update["sessionUpdate"] != "tool_call":
                raise self.blocked("unconfirmed_native_failure")
            if status != "pending":
                raise self.blocked("native_start_not_pending")
            if not is_new or len(self.attempts) >= MAX_NATIVE_TOOL_ATTEMPTS:
                subreason = "repeat_pending" if not is_new else "max_attempts"
                raise self.blocked(
                    "invalid_native_start",
                    diagnostic=f" subreason={subreason}",
                )
            title = _text(update.get("title"))
            if title.startswith("caller__") or (
                update.get("kind") == "other" and title in self.declared_names
            ):
                # caller__* and non-native declared tools never exist in Miora's cloud toolset;
                # Miora may silently drop them without a tool_call_update or notice chunk.
                self.attempts[tool_id] = "failed"
                self.caller_prefixed.add(tool_id)
                return
            self.kinds[tool_id] = _safe_tool_kind(update.get("kind"))
            tool_label = _safe_builtin_tool(title)
            if tool_label:
                self.builtin_tools[tool_id] = tool_label
            self.attempts[tool_id] = "denied" if tool_id in self.early_denials else "pending"
            self.early_denials.discard(tool_id)
            self.pending += 1
            return
        if not (confirmed_denial or sandbox_error):
            raise self.blocked("unconfirmed_native_failure")
        was_active = state in ("pending", "denied")
        self.attempts[tool_id] = "failed"
        if was_active:
            self.pending -= 1

    def only_unknown_caller_attempts(self) -> bool:
        return bool(self.attempts) and all(
            tool_id in self.caller_prefixed or tool_id.startswith("unknown_notice:")
            for tool_id in self.attempts
        )

    def validate_recovery(self, events: list[Event]) -> None:
        # Do not treat cloud output/prose as a substitute for a fresh caller proposal,
        # except when the only intercepted attempts were non-existent caller tool names.
        # Media functions injected by the gateway must not execute as a recovery action.
        calls = [call for event in events for call in (event.tool_calls or [])]
        if calls:
            if any(
                call["function"]["name"] in GATEWAY_MEDIA_TOOLS.values() for call in calls
            ):
                raise self.blocked("missing_client_proposal")
            return
        has_text = any(
            event.kind == EventKind.CONTENT and (event.content or "").strip()
            for event in events
        )
        if not (has_text and self.only_unknown_caller_attempts()):
            raise self.blocked("missing_client_proposal")

    def has_mutating_attempt(self) -> bool:
        return any(kind in ("execute", "edit") for kind in self.kinds.values())

    def blocked(
        self,
        reason: str,
        *,
        diagnostic: str = "",
        kind_label: str = "other",
        tool_label: str = "",
    ) -> MioraCloudToolBlocked:
        logger.warning("Miora ACP turn blocked: upstream_tool_blocked "
                       "(client_functions=%s reason=%s pending=%s)%s",
                       self.allowed, reason, self.pending, diagnostic)
        error = MioraCloudToolBlocked(
            "Miora requested cloud tool execution; the gateway blocked it")
        error.reason = reason
        error.kind_label = kind_label
        error.tool_label = tool_label
        return error


class MioraEmptyResponse(UpstreamTurnFailure):
    """A success terminal without an answer is an upstream failure, not a credential issue."""

    error_code = "upstream_empty_response"

    def __init__(
        self, message: str, *, public: str | None = None, retryable: bool = False
    ) -> None:
        super().__init__(message, public=public)
        self.retryable = retryable


class MioraHTTPError(UpstreamHTTPError):
    classify_status = staticmethod(classify_status)


class MioraPrepareUnavailable(MioraHTTPError):
    """Known pre-prompt failure: follows normal SOFT HTTP persistence, never turn replay."""

    def __init__(self, local_retry_until: int) -> None:
        # Fixed safe body, not the original upstream response or an upstream retry hint.
        super().__init__(502, b"Miora preparation temporarily unavailable (local_prepare_guard)")
        self.local_retry_until = local_retry_until

    def kind(self) -> ErrKind:
        return ErrKind.SOFT


class MioraLifecycleBusy(MioraHTTPError):
    """A busy sandbox is transient, not evidence that its runtime is invalid."""

    def kind(self) -> ErrKind:
        return ErrKind.SOFT


def _lifecycle_conflict(body: bytes) -> bool:
    text = body.lower()
    return (b"failedoperation.requestinprogress" in text
            and b"sandbox lifecycle or instance update is in progress" in text)


@dataclass(slots=True)
class _Account:
    identity: str = ""
    project_id: str = ""
    runtime_id: str = ""
    catalog_session_id: str = ""
    models: list[Model] = field(default_factory=list)
    selections: dict[str, tuple[str, str]] = field(default_factory=dict)
    default_tier: str = ""
    applied_tier: tuple[str, str] = ("", "")
    applied_effort: tuple[str, str] = ("", "")
    prepare_blocked_until: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


def _reset_runtime(account: _Account) -> None:
    account.runtime_id = ""
    account.catalog_session_id = ""
    account.applied_tier = ("", "")
    account.applied_effort = ("", "")


def _prepare_error_data(body: bytes) -> dict:
    """Read only the observed bounded REST envelope, never arbitrary nested text."""
    if len(body) > 8192:
        return {}
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _prepare_error_diagnostic(data: dict) -> tuple[int | None, int | None, bool | None, bool]:
    status, code, created = data.get("httpStatus"), data.get("code"), data.get("taskCreated")
    status = status if type(status) is int and 400 <= status <= 599 else None
    code = code if type(code) is int and code in (10005, 10106) else None
    created = created if type(created) is bool else None
    message = data.get("message")
    prefix = "Runtime API HTTP error 409: "
    conflict = False
    if isinstance(message, str) and message.startswith(prefix):
        inner = _prepare_error_data(message[len(prefix):].encode(errors="replace"))
        conflict = type(inner.get("code")) is int and inner.get("code") == 10106
    return status, code, created, conflict


def _is_transient_runtime_prepare_error(error: MioraHTTPError, stage: str) -> bool:
    lower = error.body.lower()
    # Preserve the existing known direct failures; the observed outer-502 wrapper
    # is accepted only at update-effort, before session creation or any prompt.
    if ((error.status == 400 and b"set effort failed" in lower)
            or (error.status >= 500 and b"runtime env sync failed" in lower)):
        return True
    data = _prepare_error_data(error.body)
    return (stage == "update-effort" and error.status == 502
            and type(data.get("code")) is int and data.get("code") == 10005
            and data.get("failed") is True and "data" in data and data["data"] is None
            and type(data.get("httpStatus")) is int and data.get("httpStatus") == 400
            and data.get("taskCreated") is False
            and data.get("message") == "set effort failed")


def _is_known_effort_failure(error: MioraHTTPError, stage: str) -> bool:
    data = _prepare_error_data(error.body)
    return (stage == "update-effort" and error.status in (400, 502)
            and type(data.get("code")) is int and data.get("code") == 10005
            and data.get("message") == "set effort failed"
            and data.get("taskCreated") is False
            and (error.status == 400 or _is_transient_runtime_prepare_error(error, stage)))


def _safe_type(value: Any) -> str:
    return {type(None): "null", bool: "boolean", int: "number", float: "number",
            str: "string", list: "array", dict: "object"}.get(type(value), "other")


def _effective_event(event: Event) -> bool:
    return (event.kind in (EventKind.CONTENT, EventKind.REASONING)
            and bool((event.content or "").strip())) or (
                event.kind == EventKind.TOOL_CALLS and bool(event.tool_calls))


def _safe_model_label(model: str, allowed: list[str]) -> str:
    return (model if model in allowed and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", model)
            else "other")


def _log_request_shape(payload: dict, model: str, account: _Account) -> None:
    # Finite enums/counts only. In particular never log names, schemas, IDs or content.
    choice = payload.get("tool_choice")
    choice_label = (choice if isinstance(choice, str) and choice in ("none", "auto", "required")
                    else "function" if isinstance(choice, dict) else "absent")
    effort = payload.get("reasoning_effort")
    roles = [item.get("role") for item in payload.get("messages", [])]
    actual = account.selections.get(model, ("", ""))[0]
    logger.info(
        "Miora request shape: model=%s actual_model=%s effort=%s effort_present=%s effort_type=%s "
        "tools_count=%d tool_choice=%s tool_choice_type=%s "
        "parallel_present=%s parallel_explicit_true=%s "
        "system_count=%d developer_count=%d user_count=%d assistant_count=%d tool_count=%d",
        _safe_model_label(model, list(account.selections)),
        _safe_model_label(actual, [item.id for item in account.models]),
        effort if isinstance(effort, str) and effort in ("low", "medium", "high") else "default",
        "reasoning_effort" in payload, _safe_type(effort),
        len(payload["tools"]) if isinstance(payload.get("tools"), list) else 0,
        choice_label, _safe_type(choice), "parallel_tool_calls" in payload,
        payload.get("parallel_tool_calls") is True,
        *(roles.count(role) for role in ("system", "developer", "user", "assistant", "tool")),
    )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _rate(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _event_progressed(event: Event) -> bool:
    if event.kind in (EventKind.CONTENT, EventKind.REASONING, EventKind.FINISH):
        return True
    usage = event.usage
    return event.kind == EventKind.USAGE and usage is not None and any(
        (value or 0) > 0
        for value in (
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_tokens,
            usage.reasoning_tokens,
        )
    )


def _credit_error_frame(frame: dict) -> bool:
    if "error" in frame:
        return True
    result = frame.get("result")
    return isinstance(result, dict) and result.get("stopReason") == "refusal"


def validate_payload(payload: dict) -> None:
    """ACP 没有采样参数入口，显式拒绝不能兑现的参数。"""
    messages = payload.get("messages", [])
    if not isinstance(messages, list):
        raise MioraToolRequestError("Miora messages 必须是对话列表")
    for message in messages:
        if not isinstance(message, dict):
            raise MioraToolRequestError("Miora 每条消息必须是 JSON 对象")
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list):
            raise MioraToolRequestError("Miora 消息 content 必须是文本或文本块列表")
        for block in content:
            if not isinstance(block, dict) or not isinstance(block.get("type"), str):
                raise MioraToolRequestError("Miora 内容块必须声明文本或图片类型")
            if block["type"] == "image_url":
                parse_image_block(block)
                continue
            if block["type"] not in ("text", "input_text"):
                raise MioraCapabilityError(
                    "Miora 当前仅支持文本和 base64 图片消息，不支持音频、文件或外链图片"
                )
            if not isinstance(block.get("text"), str):
                raise MioraToolRequestError("Miora 文本块 text 必须是字符串")
    modalities = payload.get("modalities")
    if modalities is not None:
        if (not isinstance(modalities, list)
                or not all(isinstance(item, str) for item in modalities)):
            raise MioraToolRequestError("Miora modalities 必须是文本模态列表")
        if modalities != ["text"]:
            raise MioraCapabilityError("Miora 输出 modalities 仅支持 ['text']")
    if payload.get("audio") is not None:
        raise MioraCapabilityError("Miora 当前通路不支持音频输出")
    if payload.get("prediction") is not None:
        raise MioraToolRequestError("Miora ACP 不支持 prediction 参数")
    for key, default in (("temperature", 1), ("top_p", 1),
                         ("presence_penalty", 0), ("frequency_penalty", 0)):
        if key in payload and payload[key] not in (None, default):
            raise InvalidModelName(f"Miora ACP 不支持 {key} 参数")
    for key in ("stop", "logprobs", "top_logprobs", "logit_bias", "seed", "response_format"):
        if payload.get(key) is not None:
            raise InvalidModelName(f"Miora ACP 不支持 {key} 参数")
    if payload.get("reasoning_effort") not in (None, "low", "medium", "high"):
        raise InvalidModelName("Miora reasoning_effort 只支持 low / medium / high")


_TRUSTED_ACP_HOST_SUFFIXES = (
    ".sandbox.cloudstudio.club",
    ".agentos-app.space",
)


async def validate_acp_link(link: Any) -> tuple[str, str]:
    """仅信任官方响应中的 HTTPS 沙箱地址，拒绝重定向与内网。"""
    if not isinstance(link, dict):
        raise UpstreamProtocolViolation("Miora 运行时缺少 ACP 通路")
    url, token = _text(link.get("url")), _text(link.get("token"))
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise UpstreamProtocolViolation("Miora 返回了无效 ACP 地址") from error
    host = (parts.hostname or "").lower()
    trusted_host = any(
        host.endswith(suffix) and len(host) > len(suffix)
        for suffix in _TRUSTED_ACP_HOST_SUFFIXES
    )
    if (parts.scheme != "https" or parts.username or parts.password
            or port not in (None, 443) or parts.path != "/acp"
            or not trusted_host or not token
            or parts.query or parts.fragment):
        raise UpstreamProtocolViolation("Miora 返回了不受信任的 ACP 通路")
    await ensure_public_host(host)
    return url, token


class MioraClient(LazyClients):
    def __init__(self, host: str = "https://miora.design", *, proxy: str | None = None,
                 stream_client: httpx.AsyncClient | None = None,
                 short_client: httpx.AsyncClient | None = None,
                 tool_block_retries: Callable[[], int] | int = 0,
                 tool_stream_reasoning: Callable[[], bool] | bool = False) -> None:
        self.host = host.rstrip("/")
        self._proxy = proxy
        self._stream_client = stream_client
        self._short_client = short_client
        self._tool_block_retries = (
            tool_block_retries
            if callable(tool_block_retries)
            else (lambda: int(tool_block_retries))
        )
        self._tool_stream_reasoning = (
            tool_stream_reasoning
            if callable(tool_stream_reasoning)
            else (lambda: bool(tool_stream_reasoning))
        )
        self._accounts: OrderedDict[str, _Account] = OrderedDict()
        self._identity_locks: dict[str, asyncio.Lock] = {}
        self.reload_credential: CredentialReader | None = None
        self.before_inference: Callable[[], None] | None = None

    @property
    def _rpc(self) -> httpx.AsyncClient:
        # 长GET通知流不能占用POST/RPC所需的连接名额。显式测试client仍按原约定复用；
        # 正式流量按出口代理独立建RPC池，并由LazyClients.aclose统一关闭。
        if self._stream_client is not None:
            return self._stream_client
        return self._pooled(STREAM_TIMEOUT, "miora-rpc")

    @property
    def _control(self) -> httpx.AsyncClient:
        # POST prompt自身也可能持有长SSE；回调ACK和取消须有独立的短请求名额。
        if self._stream_client is not None:
            return self._stream_client
        return self._pooled(SHORT_TIMEOUT, "miora-control")

    def _account(self, credential: MioraCredential) -> _Account:
        identity = credential.identity()
        key = f"{identity}|{credential.project_id}"
        account = self._accounts.get(key)
        if account is None:
            lock = self._identity_locks.get(identity)
            if lock is None:
                lock = asyncio.Lock()
                self._identity_locks[identity] = lock
            account = _Account(identity=identity, project_id=credential.project_id, lock=lock)
            self._accounts[key] = account
        else:
            self._accounts.move_to_end(key)
        return account

    def _runtime_aliases(self, account: _Account) -> list[_Account]:
        """The identity lock owns all bounded account aliases of a real runtime."""
        return [account, *(other for other in self._accounts.values()
                           if other is not account and account.runtime_id
                           and other.identity == account.identity
                           and other.runtime_id == account.runtime_id)]

    def _prepare_aliases(self, account: _Account) -> list[_Account]:
        # No unbounded second registry: resolved-project aliases share the existing lock/cache.
        return [account, *(other for other in self._accounts.values()
                           if other is not account and other.identity == account.identity
                           and ((account.project_id and other.project_id == account.project_id)
                                or (account.runtime_id
                                    and other.runtime_id == account.runtime_id)))]

    def _check_prepare_guard(self, account: _Account) -> None:
        aliases = self._prepare_aliases(account)
        if not account.project_id:
            # A new default-project alias cannot safely prove its project without REST.
            # Conservatively retain an identity's cached 5-minute guard until discovery
            # is allowed again. This is local policy, not an upstream identity restriction.
            aliases = [account, *(other for other in self._accounts.values()
                                  if other.identity == account.identity)]
        until = max(alias.prepare_blocked_until for alias in aliases)
        if until > int(time.time()):
            logger.info("Miora preparation isolated: source=local_prepare_guard prompt_attempts=0")
            raise MioraPrepareUnavailable(until)

    def _set_prepare_guard(self, account: _Account, until: int) -> None:
        for alias in self._prepare_aliases(account):
            alias.prepare_blocked_until = until

    def _invalidate_runtime(self, account: _Account) -> None:
        # Capture aliases before clearing the ID: by-project may return the same ID.
        for alias in self._runtime_aliases(account):
            _reset_runtime(alias)

    def _invalidate_confirmation(self, account: _Account, *, tier: bool) -> None:
        for alias in self._runtime_aliases(account):
            if tier:
                alias.applied_tier = ("", "")
            # A tier write may also reset the runtime's effort configuration.
            alias.applied_effort = ("", "")

    def _trim_accounts(self) -> None:
        for key, account in list(self._accounts.items()):
            if len(self._accounts) <= MAX_ACCOUNTS:
                break
            if account.users == 0 and not account.lock.locked():
                self._accounts.pop(key)
                if not any(other.identity == account.identity for other in self._accounts.values()):
                    self._identity_locks.pop(account.identity)

    @asynccontextmanager
    async def _using_account(self, credential: MioraCredential) -> AsyncIterator[_Account]:
        account = self._account(credential)
        account.users += 1
        self._trim_accounts()
        try:
            yield account
        finally:
            account.users -= 1
            self._trim_accounts()

    @asynccontextmanager
    async def _account_turn(self, account: _Account) -> AsyncIterator[None]:
        started = time.monotonic()
        try:
            async with asyncio.timeout(CHAT_QUEUE_TIMEOUT_SECONDS):
                await account.lock.acquire()
        except TimeoutError as error:
            raise MioraQueueTimeout("Miora 账号排队超时，请稍后重试") from error
        try:
            logger.info("Miora preparation stage: stage=identity_wait elapsed_ms=%.1f",
                        (time.monotonic() - started) * 1000)
            yield
        finally:
            account.lock.release()

    @staticmethod
    def _headers(credential: MioraCredential) -> dict[str, str]:
        return {"Authorization": f"Bearer {credential.access_token}",
                "X-Requested-With": "XMLHttpRequest", "x-Source": "web",
                "X-Product": "miora", "X-Miora-Locale": "zh-CN"}

    async def _request(self, credential: MioraCredential, method: str,
                       path: str, *, body: dict | None = None, params: dict | None = None,
                       timeout: float | None = None, anonymous: bool = False) -> Any:
        # These REST operations prepare a turn; never retry ACP prompt/output here.
        safe_prepare = path.startswith(f"{API}/cloud-agent/runtimes") or (
            path == f"{API}/cloud-agent/sessions")
        attempt = 0
        while True:
            try:
                return await self._request_once(
                    credential, method, path, body=body, params=params,
                    timeout=timeout, anonymous=anonymous)
            except MioraHTTPError as error:
                if not safe_prepare or not _lifecycle_conflict(error.body):
                    raise
                if attempt == 2:
                    raise MioraLifecycleBusy(502, error.body) from error
                attempt += 1
                await asyncio.sleep(0.5 * attempt)

    async def _request_once(self, credential: MioraCredential, method: str,
                            path: str, *, body: dict | None = None, params: dict | None = None,
                            timeout: float | None = None, anonymous: bool = False) -> Any:
        credential = current_credential(credential, self.reload_credential)
        headers = self._headers(credential)
        if anonymous:
            headers.pop("Authorization")
        response = await self._short.request(
            method, f"{self.host}{path}", headers=headers,
            json=body, params=params,
            timeout=timeout if timeout is not None else (
                150 if method == "POST" and path == f"{API}/cloud-agent/runtimes" else 30))
        if response.status_code == 429:
            body_bytes = await read_body_bounded(response)
            raise MioraHTTPError(429, body_bytes,
                                 **retry_hints(response.headers, body=body_bytes))
        data = await json_or_raise(response, MioraHTTPError, path, with_retry_hints=True)
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation("Miora 返回了无效 REST 响应")
        if data.get("code", 0) != 0:
            # Miora 可用 HTTP 200 传业务错误（新项目尚无 runtime 时 httpStatus=404）。
            status = data.get("httpStatus")
            if isinstance(status, bool) or not isinstance(status, int) or not 400 <= status <= 599:
                status = 400
            body_bytes = json.dumps(data, ensure_ascii=False).encode()
            raise MioraHTTPError(status, body_bytes,
                                 **retry_hints(response.headers, body=body_bytes))
        return data.get("data", data)

    @asynccontextmanager
    async def _open_connection(self, endpoint: str, token: str) -> AsyncIterator[AcpConnection]:
        stream, rpc, control = self._stream, self._rpc, self._control
        configured_timeout = get_stream_timeout()
        acp_kwargs: dict[str, Any] = {"post_client": rpc, "control_client": control}
        if configured_timeout is not None and configured_timeout > 300.0:
            acp_kwargs["timeout"] = configured_timeout
        async with self._lease_pool_clients(stream, rpc, control):
            connection = AcpConnection(stream, endpoint, token, **acp_kwargs)
            try:
                await connection.__aenter__()
            except httpx.PoolTimeout:
                await self._recycle_pooled("stream", stream)
                raise
            try:
                yield connection
            except httpx.PoolTimeout:
                await self._recycle_pooled("miora-rpc", rpc)
                await self._recycle_pooled("miora-control", control)
                raise
            finally:
                await connection.__aexit__(None, None, None)

    @asynccontextmanager
    async def _connection(self, credential: MioraCredential, account: _Account,
                          endpoint: str, token: str) -> AsyncIterator[AcpConnection]:
        async with AsyncExitStack() as stack:
            try:
                connection = await stack.enter_async_context(self._open_connection(endpoint, token))
            except AcpHTTPError as error:
                if error.status != 401:
                    raise
                # 仅重开尚未发 prompt 的连接；不重放可能已计费的推理。
                endpoint, token = await self._runtime(credential, account)
                connection = await stack.enter_async_context(self._open_connection(endpoint, token))
            yield connection

    async def _project(self, credential: MioraCredential, account: _Account) -> str:
        if account.project_id:
            return account.project_id
        listing = await self._request(credential, "GET", f"{API}/workflow/list", params={
            "type": "my", "page": 1, "pageSize": 100, "keyword": PROJECT_TITLE})
        if not isinstance(listing, dict) or not isinstance(listing.get("list"), list):
            raise UpstreamProtocolViolation("Miora 项目列表格式异常")
        items = listing["list"]
        for item in items:
            if isinstance(item, dict) and item.get("title") == PROJECT_TITLE:
                project = _text(item.get("id"))
                if project:
                    account.project_id = project
                    return project
        project = await self._request(credential, "POST", f"{API}/workflow/create",
                                      body={"title": PROJECT_TITLE})
        project_id = _text(project)
        if not project_id:
            raise UpstreamProtocolViolation("Miora 创建项目未返回项目标识")
        account.project_id = project_id
        return project_id

    async def _runtime(self, credential: MioraCredential, account: _Account) -> tuple[str, str]:
        project = await self._project(credential, account)
        if not account.runtime_id:
            try:
                existing = await self._request(
                    credential, "GET", f"{API}/cloud-agent/runtimes/by-project/{project}")
            except MioraHTTPError as error:
                if error.status != 404:
                    raise
                existing = {}
            if not isinstance(existing, dict):
                raise UpstreamProtocolViolation("Miora 运行时查询格式异常")
            account.runtime_id = _text(existing.get("runtimeId"))
        if account.runtime_id:
            try:
                runtime = await self._request(
                    credential, "GET", f"{API}/cloud-agent/runtimes/{account.runtime_id}"
                )
            except MioraHTTPError as error:
                if error.status != 404:
                    raise
                runtime = {}
            if isinstance(runtime, dict) and not (
                isinstance(runtime.get("links"), dict) and runtime["links"].get("acpLink")
            ):
                self._invalidate_runtime(account)
        if not account.runtime_id:
            runtime = await self._request(
                credential, "POST", f"{API}/cloud-agent/runtimes", body={"projectId": project}
            )
            account.runtime_id = _text(runtime.get("id")) if isinstance(runtime, dict) else ""
        if not account.runtime_id:
            raise UpstreamProtocolViolation("Miora 运行时缺少标识")
        if not isinstance(runtime, dict):
            raise UpstreamProtocolViolation("Miora 运行时通路格式异常")
        links = runtime.get("links")
        link = links.get("acpLink") if isinstance(links, dict) else None
        return await validate_acp_link(link)

    async def _session(self, credential: MioraCredential, account: _Account) -> str:
        data = await self._request(credential, "POST", f"{API}/cloud-agent/sessions", body={
            "projectId": account.project_id, "runtimeId": account.runtime_id,
            "clientInstanceId": str(uuid.uuid4()), "title": "2apis API request"})
        session = _text(data.get("sessionId")) if isinstance(data, dict) else ""
        if not session:
            raise UpstreamProtocolViolation("Miora 创建会话未返回标识")
        return session

    @staticmethod
    async def _initialize(connection: AcpConnection, session: str) -> dict:
        await connection.call("initialize", {"protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False}})
        return await connection.call("session/load", {
            "sessionId": session, "cwd": "/workspace", "mcpServers": []})

    async def fetch_models(self, credential: MioraCredential) -> list[Model]:
        async with self._using_account(credential) as account, self._account_turn(account):
            return await self._fetch_models_locked(credential, account)

    async def _fetch_models_locked(self, credential: MioraCredential,
                                   account: _Account) -> list[Model]:
        """Catalogue preflight with an already-owned identity lock; never reacquire it."""
        self._check_prepare_guard(account)
        started = time.monotonic()
        tiers = await self._request(credential, "GET", f"{API}/public/cloud-agent/tiers")
        attempt = 0
        while True:
            try:
                endpoint, token = await self._runtime(credential, account)
                if not account.catalog_session_id:
                    account.catalog_session_id = await self._session(credential, account)
                async with self._connection(credential, account, endpoint, token) as connection:
                    loaded = await self._initialize(connection, account.catalog_session_id)
                models, selections = catalog_models(loaded, tiers)
                break
            except AcpHTTPError as error:
                self._invalidate_runtime(account)
                if attempt == 0 and error.status in (502, 503):
                    attempt = 1
                    logger.info(
                        "Miora catalog ACP HTTP %d; retrying once with runtime revalidation",
                        error.status,
                    )
                    continue
                raise
            except UpstreamProtocolViolation:
                # 链路无效或目录快照缺失：只丢本地引用，下一轮按原规则重新校验。
                self._invalidate_runtime(account)
                raise
        account.models, account.selections = models, selections
        account.default_tier = default_tier(tiers)
        logger.info("Miora preparation stage: stage=catalog elapsed_ms=%.1f attempt=%d",
                    (time.monotonic() - started) * 1000, attempt)
        return list(models)

    async def probe_quota(self, credential: MioraCredential) -> Quota:
        data = await self._request(credential, "POST", "/api/miora-billing/credit", body={})
        try:
            total = float(data["totalAmount"])
            used = float(data["usedAmount"])
        except (KeyError, TypeError, ValueError) as error:
            raise UpstreamProtocolViolation("Miora 积分响应缺少有效余额") from error
        if not math.isfinite(total) or not math.isfinite(used) or total < 0 or used < 0:
            raise UpstreamProtocolViolation("Miora 积分响应包含无效余额")
        moment = int(time.time())
        try:
            subscription = await self._request(
                credential, "POST", "/api/miora-billing/subscription", body={})
        except (httpx.HTTPError, MioraHTTPError, UpstreamProtocolViolation, RecursionError):
            # 订阅补充探测失败不打坏已拿到的积分，也不能把未知账号猜成 free。
            subscription = None
        detail = {"miora_subscription": subscription_state(subscription, now=moment)}
        remaining = max(0, total - used)
        next_expiring = next_expiring_credit(data, now=moment, remaining=remaining)
        packages, ladder = None, None
        packages_status = "ok"
        try:
            overview = await self._request(credential, "POST", PACKS_API, body={})
            packages, ladder = credit_packages(overview, now=moment)
        except (httpx.HTTPError, MioraHTTPError, UpstreamProtocolViolation, RecursionError):
            # 明细失败仍保留已拿到的汇总与真实最早作废批次，不伪造原始积分包。
            packages_status = "summary_only" if next_expiring is not None else "unavailable"
            ladder = [next_expiring] if next_expiring is not None else None
        detail["miora_credits"] = {
            "packages_status": packages_status,
            "next_expiring": ({"credit": next_expiring[1], "expires_at": next_expiring[0]}
                              if next_expiring is not None else None),
        }
        return Quota(remaining=remaining, total=total, cycle_end=ladder[0][0] if ladder else None,
                     expiry_ladder=ladder, packages=packages, probed_at=moment, detail=detail,
                     zero_evidence=(subscription is not None and packages_status == "ok"
                                    and matching_amounts(data["totalAmount"], data["usedAmount"])
                                    and not any(p["usable"] and p["total"] > p["used"]
                                                for p in packages)))

    async def refresh_token(self, credential: MioraCredential) -> dict:
        if not credential.refresh_token:
            raise UpstreamReloginRequired("Miora 缺少刷新令牌，需重新登录")
        response = await self._short.post(f"{self.host}/api/auth/refresh-token",
                                          json={"refresh_token": credential.refresh_token})
        if response.status_code == 429:
            body_bytes = await read_body_bounded(response)
            raise MioraHTTPError(429, body_bytes,
                                 **retry_hints(response.headers, body=body_bytes))
        if response.status_code in (400, 401):
            raise UpstreamReloginRequired("Miora 刷新令牌已失效，需重新登录")
        data = await json_or_raise(response, MioraHTTPError, "Miora token refresh",
                                   with_retry_hints=True)
        if not isinstance(data, dict) or not _text(data.get("access_token")):
            raise UpstreamProtocolViolation("Miora 刷新响应缺少 access_token")
        if not _text(data.get("refresh_token")):
            raise UpstreamProtocolViolation("Miora 刷新响应缺少 refresh_token")
        old = credential.to_dict()
        old.pop("expires_at", None)
        refreshed = MioraCredential.from_dict({**old, **data})
        # access/refresh票来自不同账号时，上游可能为刷新票签发另一身份；不能换号落库。
        # 只核对新access token自己的sub，不能借merged里的旧uid证明新票身份。
        if credential.uid and jwt_subject(refreshed.access_token) != credential.uid:
            raise UpstreamReloginRequired("Miora 刷新票据与当前账号身份不一致，需重新登录")
        return refreshed.to_dict()

    async def stream_chat(self, credential: MioraCredential, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        validate_payload(payload)
        async with self._using_account(credential) as account:
            if not account.models:
                await self.fetch_models(credential)
            if account.selections.get(model) is None:
                raise MioraModelUnavailable("Miora 不提供指定模型")
            async with self._account_turn(account), aclosing(
                self.stream_chat_locked(credential, payload, model, account)
            ) as stream:
                async for event in stream:
                    yield event

    async def stream_chat_locked(self, credential: MioraCredential, payload: dict,
                                 model: str, account: _Account) -> AsyncIterator[Event]:
        """Consume a provider-owned identity turn without acquiring another runtime lock."""
        if not account.lock.locked() or account.identity != credential.identity():
            raise ValueError("Miora runtime turn is not acquired for this credential")
        validate_payload(payload)
        self._check_prepare_guard(account)
        prompt = prepare_prompt(payload)
        _log_request_shape(payload, model, account)
        if self.before_inference is not None:
            self.before_inference()
        current = current_credential(credential, self.reload_credential)
        if current.project_id != credential.project_id:
            raise InvalidModelName("Miora project changed while this request was queued")
        if not account.models:
            await self._fetch_models_locked(current, account)
        # Runtime tier/effort and model availability remain serialized for the whole turn.
        selected = account.selections.get(model)
        if selected is None:
            raise MioraModelUnavailable("Miora 模型目录已更新，不再提供指定模型")
        if any(item.get("type") == "image" for item in prompt):
            supports_img = next(
                (item.supports_images for item in account.models if item.id == model), True,
            )
            if supports_img is False:
                raise MioraCapabilityError("当前 Miora 模型不支持图片输入")
        async with aclosing(
            self._stream_session(current, account, payload, prompt, selected)
        ) as stream:
            async for event in stream:
                yield event

    async def _stream_session(
        self,
        credential: MioraCredential,
        account: _Account,
        payload: dict,
        prompt: list[dict],
        selected: tuple[str, str],
    ) -> AsyncIterator[Event]:
        tools_active = bool(payload.get("tools")) and payload.get("tool_choice") != "none"
        # Hot values 2/3 remain readable for compatibility, but never grant >1 extra prompt.
        format_retries = min(1, max(0, int(self._tool_block_retries()))) if tools_active else 0
        stream_reasoning = bool(self._tool_stream_reasoning()) if tools_active else False
        current_prompt = prompt
        attempt = 0
        started = time.monotonic()
        first_event_ms = first_content_ms = last_content_ms = None
        content_seen = reasoning_seen = tool_seen = False
        try:
            while True:
                can_retry = attempt == 0 and format_retries > 0
                retry_unknown = [False] if attempt == 0 else None
                emitted = False
                try:
                    async with aclosing(
                        self._stream_session_once(
                            credential, account, payload, current_prompt, selected,
                            retry_unknown, buffer_for_retry=can_retry,
                            stream_reasoning=stream_reasoning,
                        )
                    ) as stream:
                        async for event in stream:
                            elapsed = (time.monotonic() - started) * 1000
                            if _effective_event(event):
                                emitted = True
                                if first_event_ms is None:
                                    first_event_ms = elapsed
                                if event.kind == EventKind.CONTENT:
                                    content_seen = True
                                    if first_content_ms is None:
                                        first_content_ms = elapsed
                                    last_content_ms = elapsed
                                elif event.kind == EventKind.REASONING:
                                    reasoning_seen = True
                                else:
                                    tool_seen = True
                            yield event
                except MioraCloudToolBlocked as error:
                    if not can_retry or emitted or not error.safe_to_retry:
                        raise
                    attempt += 1
                    logger.info(
                        "Miora cloud-tool block recovery: reason=%s kind=%s "
                        "extra_turn_attempts=%d cap=1",
                        error.reason, error.kind_label, attempt,
                    )
                    reset_first_event_deadline()
                    current_prompt = [*prompt, {
                        "type": "text",
                        "text": (
                            "\nCorrection: Your previous attempt invoked a Miora built-in cloud "
                            "tool (such as ToolSearch, DeferExecuteTool, Fetch, WebSearch, or "
                            "Agent), which is forbidden and was blocked. Do NOT invoke ANY "
                            "native Miora tool. All caller__* functions exist only on the "
                            "caller's machine. Follow the exact caller contract below and return "
                            "only the JSON function proposal (or final text if no tool is "
                            "needed).\n"
                            + client_handoff_contract(payload)
                        ),
                    }]
                    continue
                except MioraToolResponseError as error:
                    if not can_retry or emitted:
                        raise
                    attempt += 1
                    logger.info("Miora format correction: reason=%s extra_turn_attempts=%d cap=1",
                                error.error_code, attempt)
                    reset_first_event_deadline()
                    current_prompt = [*prompt, {
                        "type": "text",
                        "text": ("\nCorrection: Your previous attempt returned malformed JSON. "
                                 "Follow the same caller contract as the original request.\n"
                                 + client_handoff_contract(payload)),
                    }]
                    continue
                except MioraEmptyResponse as error:
                    if attempt or emitted or not error.retryable:
                        raise
                    attempt += 1
                    logger.info("Miora empty response recovery: extra_turn_attempts=1 cap=1")
                    reset_first_event_deadline()
                    continue
                # Native/permission policy failures and true refusal are deliberately not caught.
                if retry_unknown and retry_unknown[0]:
                    attempt += 1
                    reset_first_event_deadline()
                    current_prompt = [*current_prompt, {
                        "type": "text",
                        "text": ("\nReminder: Do NOT emit any native tool call block or invoke "
                                 "caller__* through Miora's native tool channel. "
                                 "If a caller function is needed or required, put only its JSON "
                                 "proposal in the final assistant text as described above."),
                    }]
                    continue
                return
        finally:
            logger.info(
                "Miora delivery stages: turn_attempts=%d extra_turn_attempts=%d "
                "first_effective_event_ms=%s first_content_ms=%s last_content_ms=%s "
                "elapsed_ms=%.1f content_seen=%s reasoning_seen=%s tool_seen=%s",
                attempt + 1, attempt, first_event_ms, first_content_ms, last_content_ms,
                (time.monotonic() - started) * 1000, content_seen, reasoning_seen, tool_seen,
            )

    async def _prepare_turn(
        self,
        credential: MioraCredential,
        account: _Account,
        payload: dict,
        tier: str,
    ) -> tuple[str, str, str]:
        """Confirm runtime/tier/effort before creating this turn's isolated session."""
        self._check_prepare_guard(account)
        attempt = 0
        known_failure_seen = False
        while True:
            stage_started = time.monotonic()
            endpoint, token = await self._runtime(credential, account)
            logger.info("Miora preparation stage: stage=runtime elapsed_ms=%.1f attempt=%d",
                        (time.monotonic() - stage_started) * 1000, attempt)
            stage = "update-subagent-models"
            try:
                desired_effort = payload.get("reasoning_effort") or "medium"
                # Reuse only successful matching confirmations under the shared identity
                # lock. Every runtime write revokes all aliases before awaiting upstream.
                for alias in self._runtime_aliases(account):
                    if alias.applied_tier == (account.runtime_id, tier):
                        account.applied_tier = alias.applied_tier
                    if alias.applied_effort == (account.runtime_id, desired_effort):
                        account.applied_effort = alias.applied_effort
                need_tier = bool(tier) and account.applied_tier != (account.runtime_id, tier)
                # Both writes mutate the same runtime: confirm tier before effort,
                # with no sibling task left writing after a failure/reset.
                if need_tier:
                    stage_started = time.monotonic()
                    self._invalidate_confirmation(account, tier=True)
                    await self._request(
                        credential, "POST",
                        f"{API}/cloud-agent/runtimes/{account.runtime_id}/update-subagent-models",
                        body={"tierKey": tier},
                    )
                    account.applied_tier = (account.runtime_id, tier)
                    logger.info("Miora preparation stage: stage=tier elapsed_ms=%.1f attempt=%d",
                                (time.monotonic() - stage_started) * 1000, attempt)
                stage = "update-effort"
                if account.applied_effort != (account.runtime_id, desired_effort):
                    stage_started = time.monotonic()
                    self._invalidate_confirmation(account, tier=False)
                    await self._request(
                        credential, "POST",
                        f"{API}/cloud-agent/runtimes/{account.runtime_id}/update-effort",
                        body={"effort": desired_effort},
                    )
                    account.applied_effort = (account.runtime_id, desired_effort)
                    logger.info("Miora preparation stage: stage=effort elapsed_ms=%.1f attempt=%d",
                                (time.monotonic() - stage_started) * 1000, attempt)
                stage = "session"
                stage_started = time.monotonic()
                session = await self._session(credential, account)
                logger.info("Miora preparation stage: stage=session elapsed_ms=%.1f attempt=%d",
                            (time.monotonic() - stage_started) * 1000, attempt)
                self._set_prepare_guard(account, 0)
                return endpoint, token, session
            except MioraHTTPError as error:
                error.prepare_stage = stage
                status, code, created, conflict = _prepare_error_diagnostic(
                    _prepare_error_data(error.body)
                )
                logger.warning(
                    "Miora preparation failed: stage=%s outer_status=%d business_status=%s "
                    "business_code=%s task_created=%s session_conflict=%s attempt=%d",
                    stage, error.status, status, code, created, conflict, attempt,
                )
                if isinstance(error, MioraLifecycleBusy):
                    raise
                known_failure = _is_known_effort_failure(error, stage)
                if attempt == 1 and known_failure_seen and known_failure:
                    until = int(time.time()) + PREPARE_GUARD_SECONDS
                    self._set_prepare_guard(account, until)
                    logger.warning("Miora preparation isolated: source=local_prepare_guard "
                                   "prompt_attempts=0 revalidation_attempts=1")
                    raise MioraPrepareUnavailable(until) from error
                if _is_transient_runtime_prepare_error(error, stage):
                    known_failure_seen = known_failure
                    # Revalidate once via the existing by-project/detail/create protocol.
                    # It may return the same runtime; never claim a fresh cloud instance.
                    self._invalidate_runtime(account)
                    if attempt == 0:
                        attempt = 1
                        logger.info(
                            "Miora runtime prepare hit transient HTTP %d; "
                            "retrying once with runtime revalidation",
                            error.status,
                        )
                        continue
                    if error.status == 400:
                        wrapped = MioraHTTPError(502, error.body)
                        wrapped.prepare_stage = stage
                        raise wrapped from error
                    raise
                if error.status >= 500:
                    self._invalidate_runtime(account)
                raise
            except httpx.TimeoutException:
                self._invalidate_runtime(account)
                raise

    async def _stream_session_once(
        self,
        credential: MioraCredential,
        account: _Account,
        payload: dict,
        prompt: list[dict],
        selected: tuple[str, str],
        retry_refusal: list[bool] | None = None,
        *,
        buffer_for_retry: bool = False,
        stream_reasoning: bool = False,
    ) -> AsyncIterator[Event]:
        raw_model, tier = selected
        paid = next(
            (item.credit_rate != 0 for item in account.models if item.id == raw_model),
            True,
        )
        tier = tier or account.default_tier
        tools = bool(payload.get("tools"))
        handoff = _ToolHandoff(
            tools and payload.get("tool_choice") != "none",
            declared_tool_names(payload),
        )
        text: list[str] = []
        buffered_events: list[Event] = []
        text_length = 0
        has_reply = False
        progressed = False
        yielded_visible = False
        finish: Event | None = None
        async with AsyncExitStack() as stack:
            connect_attempt = 0
            while True:
                stack.callback(diagnostics.acp_stage, "stack_exit")
                diagnostics.acp_stage("prepare")
                endpoint, token, session = await self._prepare_turn(
                    credential, account, payload, tier,
                )
                try:
                    setup_started = time.monotonic()
                    diagnostics.acp_stage("connect")
                    connection = await stack.enter_async_context(
                        self._connection(credential, account, endpoint, token)
                    )
                    diagnostics.acp_stage("initialize")
                    loaded = await self._initialize(connection, session)
                    diagnostics.acp_stage("set_model")
                    model_selection = await connection.call(
                        "session/set_model", {"sessionId": session, "modelId": raw_model}
                    )
                    if cloud_tools_auto_approved(loaded) or cloud_tools_auto_approved(
                        model_selection
                    ):
                        # 切离 bypassPermissions/acceptEdits；实测沙箱在 default/plan 下仍可能免审
                        # 执行部分内置工具，因此后文的 fail-closed 云端输出拦截仍是最终防线。
                        mode = await connection.call("session/set_mode", {
                            "sessionId": session, "modeId": "default",
                        })
                        if cloud_tools_auto_approved(mode):
                            raise UpstreamProtocolViolation("Miora 未关闭云端工具自动审批")
                    logger.info(
                        "Miora preparation stage: stage=acp_setup elapsed_ms=%.1f attempt=%d",
                        (time.monotonic() - setup_started) * 1000, connect_attempt)
                    break
                except AcpHTTPError as error:
                    await stack.aclose()
                    self._invalidate_runtime(account)
                    if connect_attempt == 0 and error.status in (502, 503):
                        connect_attempt = 1
                        logger.info(
                            "Miora ACP pre-prompt HTTP %d; retrying once with runtime revalidation",
                            error.status,
                        )
                        continue
                    raise
                except UpstreamProtocolViolation:
                    await stack.aclose()
                    self._invalidate_runtime(account)
                    raise
            prompt_started = time.monotonic()
            callback_count = denial_ack_count = 0
            logger.info("Miora prompt submitted: prompt_attempts=1")
            if diagnostics.enabled():
                diagnostics.log_shape(payload, prompt=prompt)
            try:
                diagnostics.acp_stage("prompt")
                async with aclosing(connection.rpc_frames("session/prompt", {
                        "sessionId": session, "prompt": prompt})) as frames:
                    async for frame in frames:
                        if isinstance(frame, AcpPermissionDenied):
                            denial_ack_count += 1
                            progressed = True
                            handoff.deny(frame.tool_call_id)
                            continue
                        callback_count += int("method" in frame and "id" in frame)
                        params = frame.get("params")
                        if (isinstance(params, dict)
                                and params.get("sessionId") not in (None, session)):
                            continue
                        update = native_tool_update(frame)
                        if update is not None:
                            if params.get("sessionId") != session:
                                raise handoff.blocked("session_mismatch")
                            progressed = True
                            handoff.observe(update)
                            # Discard any draft before the native attempt or while it was pending.
                            text.clear()
                            text_length = 0
                            continue
                        for event in parse_update(frame):
                            if (
                                event.kind == EventKind.CONTENT
                                and handoff.consume_unknown_caller_notice(event.content or "")
                            ):
                                text.clear()
                                text_length = 0
                                continue
                            chunk_text = (event.content or "").strip()
                            if event.kind == EventKind.CONTENT and not progressed:
                                if _UPSTREAM_RATE_LIMIT_NOTICE.search(chunk_text):
                                    rate_error = MioraHTTPError(429, b"rate limit exceeded")
                                    rate_error.may_be_credit_exhausted = paid
                                    raise rate_error
                                if _UPSTREAM_EMPTY_STREAM_NOTICE.search(chunk_text):
                                    raise MioraHTTPError(502, b"upstream empty stream")
                            if (
                                tools
                                and event.kind == EventKind.CONTENT
                                and text
                                and _UPSTREAM_RATE_LIMIT_NOTICE.search(chunk_text)
                            ):
                                # Do not append a post-proposal 489 notice onto buffered tool JSON.
                                continue
                            if handoff.pending and event.kind != EventKind.USAGE:
                                if event.kind in (EventKind.FINISH, EventKind.ERROR):
                                    raise handoff.blocked("pending_at_terminal")
                                continue
                            if event.kind == EventKind.ERROR:
                                # One terminal failure, with no partial tool proposals or replay.
                                is_refusal = (
                                    not getattr(connection, "prompt_callback_seen", False)
                                    and _credit_error_frame(frame)
                                )
                                raise UpstreamIncompleteResponse(
                                    "Miora 对话未成功结束",
                                    stop_reason=(
                                        "refusal"
                                        if "error" not in frame
                                        and frame["result"].get("stopReason") == "refusal"
                                        else None
                                    ),
                                    may_be_credit_exhausted=(
                                        paid and not progressed and is_refusal
                                    ),
                                    retryable_before_output=(
                                        is_refusal
                                        and not yielded_visible
                                        and (
                                            not handoff.attempts
                                            or handoff.only_unknown_caller_attempts()
                                        )
                                    ),
                                )
                            progressed = progressed or _event_progressed(event)
                            if tools and event.kind == EventKind.CONTENT:
                                text_length += len(event.content or "")
                                if text_length > MAX_TOOL_RESPONSE_CHARS:
                                    raise UpstreamProtocolViolation("Miora 工具响应超过大小上限")
                                text.append(event.content or "")
                            elif event.kind == EventKind.FINISH:
                                finish = event
                            elif (
                                tools
                                and buffer_for_retry
                                and not (stream_reasoning and event.kind == EventKind.REASONING)
                            ):
                                buffered_events.append(event)
                            else:
                                if (event.kind == EventKind.CONTENT
                                        and (event.content or "").strip()):
                                    has_reply = True
                                if event.kind != EventKind.USAGE:
                                    yielded_visible = True
                                yield event
            except MioraCloudToolBlocked as error:
                error.retryable = (
                    not yielded_visible and error.reason == "client_functions_disabled"
                )
                known_non_mutating = error.reason in (
                    "invalid_native_start",
                    "missing_client_proposal",
                ) or (
                    error.reason in (
                        "native_output_present",
                        "unconfirmed_native_failure",
                        "pending_at_terminal",
                    )
                    and (
                        error.kind_label in ("fetch", "search")
                        or error.tool_label in (
                            "fetch",
                            "agent",
                            "web_search",
                            "tool_search",
                            "defer_execute",
                            "skill",
                        )
                    )
                )
                error.safe_to_retry = (
                    tools
                    and not yielded_visible
                    and denial_ack_count == 0
                    and error.kind_label not in ("execute", "edit")
                    and not handoff.has_mutating_attempt()
                    and known_non_mutating
                )
                raise
            except UpstreamIncompleteResponse as error:
                if (
                    retry_refusal is not None
                    and getattr(error, "stop_reason", None) != "refusal"
                    and not yielded_visible
                    and handoff.only_unknown_caller_attempts()
                ):
                    retry_refusal[0] = True
                    return
                if not progressed and getattr(error, "stop_reason", None) != "refusal":
                    self._invalidate_runtime(account)
                if not paid or progressed:
                    error.may_be_credit_exhausted = False
                if error.retryable_before_output and (
                    yielded_visible
                    or (
                        bool(handoff.attempts)
                        and not handoff.only_unknown_caller_attempts()
                    )
                ):
                    error.retryable_before_output = False
                raise
            finally:
                logger.info(
                    "Miora terminal shape: source=%s stop_reason=%s callback_seen=%s "
                    "callback_count=%d denial_ack_count=%d output_emitted=%s "
                    "prompt_elapsed_ms=%.1f",
                    getattr(connection, "prompt_terminal_source", "unknown"),
                    getattr(connection, "prompt_stop_reason", "missing"),
                    getattr(connection, "prompt_callback_seen", False),
                    getattr(connection, "prompt_callback_count", callback_count), denial_ack_count,
                    yielded_visible, (time.monotonic() - prompt_started) * 1000,
                )
                if finish is None:
                    await connection.notify("session/cancel", {"sessionId": session})
        if handoff.pending:
            raise handoff.blocked("pending_without_failure")
        if finish is None:
            raise UpstreamIncompleteResponse("Miora 对话缺少终态")
        pending_events: list[Event] = []
        if tools:
            response = "".join(text)
            try:
                events = parse_response(response, payload) if response.strip() else []
            except MioraToolResponseError as error:
                if denial_ack_count or (handoff.attempts
                                        and not handoff.only_unknown_caller_attempts()):
                    # Malformed text after a native/permission denial is not permission
                    # to replay that submitted turn. Unknown caller notices stay recoverable.
                    raise handoff.blocked("invalid_client_proposal_after_native") from error
                raise
            if handoff.attempts:
                handoff.validate_recovery(events)
                logger.info("Miora ACP native denial followed by a validated caller proposal")
            for event in events:
                if event.kind == EventKind.TOOL_CALLS:
                    finish = Event(kind=EventKind.FINISH, finish_reason="tool_calls")
                    has_reply = True
                elif (event.content or "").strip():
                    has_reply = True
            pending_events = [*buffered_events, *events]
        if not has_reply:
            raise MioraEmptyResponse(
                "Miora returned no answer content or client tool calls",
                retryable=not yielded_visible and not handoff.attempts,
            )
        for event in pending_events:
            yield event
        yield finish


def catalog_models(loaded: Any, tiers: Any) -> tuple[list[Model], dict[str, tuple[str, str]]]:
    """ACP 权威目录与网页模式目录合并，全部映射回真实 modelId。"""
    root = loaded.get("models") if isinstance(loaded, dict) else None
    meta = root.get("_meta") if isinstance(root, dict) else None
    namespace = meta.get("codebuddy.ai") if isinstance(meta, dict) else None
    raw = namespace.get("availableModels") if isinstance(namespace, dict) else None
    if not isinstance(raw, list) or not raw:
        raise UpstreamProtocolViolation("Miora ACP 缺少模型目录")
    tier_items = tiers if isinstance(tiers, list) else []
    by_model = {_text(item.get("modelId")): item for item in tier_items if isinstance(item, dict)}
    models: list[Model] = []
    selections: dict[str, tuple[str, str]] = {}
    raw_ids = {_text(item.get("id")) for item in raw if isinstance(item, dict)}
    for item in raw:
        if not isinstance(item, dict):
            continue
        model_id = _text(item.get("id"))
        if not model_id or model_id in selections:
            continue
        if model_retired("miora", model_id):
            continue
        tier = by_model.get(model_id, {})
        name = _text(item.get("name")) or model_id
        # 同渠道标准/免费路由不是可互换的原始 ID；通用命名会剥 free，须保留路由区别。
        if f"{model_id}-free" in raw_ids:
            name += " 标准路由"
        elif model_id.endswith("-free") and model_id[:-5] in raw_ids:
            name += " 免费路由"
        models.append(Model(id=model_id, name=name,
            credit_rate=_rate(tier.get("billingFactor")),
            max_input_tokens=_positive_int(item.get("maxInputTokens")),
            max_output_tokens=_positive_int(item.get("maxOutputTokens")),
            supports_images=item.get("supportsImages") is True,
            supports_tool_call=True, supports_reasoning=item.get("supportsReasoning") is True,
            **model_access(item, tier)))
        if models[-1].account_available is not False:
            selections[model_id] = (model_id, _text(tier.get("tierKey")))
    by_raw_model = {item.id: item for item in models}
    for item in tier_items:
        if not isinstance(item, dict) or item.get("category") != "tier":
            continue
        tier_key, raw_id = _text(item.get("tierKey")), _text(item.get("modelId"))
        if not tier_key or raw_id not in selections:
            continue
        model_id = f"miora-{tier_key}"
        locales = item.get("locales")
        chinese = locales.get("zh-CN") if isinstance(locales, dict) else None
        name = _text(chinese.get("name")) if isinstance(chinese, dict) else ""
        models.append(Model(id=model_id, name=name or tier_key,
                            credit_rate=_rate(item.get("billingFactor")),
                            supports_images=by_raw_model[raw_id].supports_images,
                            supports_tool_call=True,
                            **model_access(item)))
        if models[-1].account_available is not False:
            selections[model_id] = (raw_id, tier_key)
    if not models:
        raise UpstreamProtocolViolation("Miora ACP 返回了空模型目录")
    return models, selections


def default_tier(tiers: Any) -> str:
    """仅恢复目录明确标记的真实默认 tier，不推测固定上游值。"""
    if not isinstance(tiers, list):
        return ""
    for item in tiers:
        if isinstance(item, dict) and item.get("isDefault") is True:
            tier = _text(item.get("tierKey"))
            if tier:
                return tier
    return ""


def cloud_tools_auto_approved(loaded: dict) -> bool:
    modes = loaded.get("modes")
    return isinstance(modes, dict) and modes.get("currentModeId") in (
        "bypassPermissions", "acceptEdits",
    )


def native_tool_update(frame: dict) -> dict | None:
    params = frame.get("params")
    if frame.get("method") != "session/update" or not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    namespace = meta.get("codebuddy.ai") if isinstance(meta, dict) else None
    if isinstance(namespace, dict) and namespace.get("mode") == "history":
        return None
    update = params.get("update")
    if (isinstance(update, dict)
            and update.get("sessionUpdate") in ("tool_call", "tool_call_update")):
        return update
    return None
