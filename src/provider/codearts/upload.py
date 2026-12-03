"""Fit CodeArts requests to a budget measured in serialized UTF-8 bytes."""

from __future__ import annotations

import json
import logging
from typing import Any

from ...engine.compress import DEFAULT_MIN_KEEP_MESSAGES, group_atomic
from ...engine.tool_output import compress_tool_outputs
from ..base import UpstreamUploadTooLarge

DEFAULT_UPLOAD_MAX_BYTES = 1024 * 1024
logger = logging.getLogger(__name__)


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def fit_upload(body: dict[str, Any], max_bytes: int, *, trim_history: bool = True) -> bytes:
    raw = _encode(body)
    if max_bytes == 0 or len(raw) <= max_bytes:
        return raw

    messages = body.get("messages")
    if not trim_history or not isinstance(messages, list) or not messages:
        raise _too_large(max_bytes)

    groups = group_atomic(messages)
    latest_user = max((i for i, group in enumerate(groups)
                       if group[0].get("role") == "user"), default=-1)
    tail_start = len(messages) - DEFAULT_MIN_KEEP_MESSAGES
    older_groups: list[int] = []
    parts: list[list[bytes]] = []
    offset = 0
    for index, group in enumerate(groups):
        offset += len(group)
        if (offset <= tail_start and index != latest_user
                and group[0].get("role") != "system"):
            older_groups.append(index)
            group = compress_tool_outputs(group)
        parts.append([_encode(message) for message in group])

    # Keep the exact overhead of the remaining envelope, including fields after messages.
    fields = {key: value for key, value in body.items() if key != "messages"}
    envelope = _encode({**fields, "messages": []})
    size = len(envelope) + sum(len(part) + 1 for group in parts for part in group) - 1
    for index in older_groups:
        if size <= max_bytes:
            break
        size -= sum(len(part) + 1 for part in parts[index])
        parts[index] = []
    if size > max_bytes:
        older_set = set(older_groups)
        for index, group in enumerate(groups):
            if index in older_set or not parts[index] or group[0].get("role") == "system":
                continue
            compacted_parts = [_encode(message) for message in compress_tool_outputs(group)]
            delta = sum(len(part) + 1 for part in parts[index]) - sum(
                len(part) + 1 for part in compacted_parts
            )
            if delta > 0:
                parts[index] = compacted_parts
                size -= delta
                if size <= max_bytes:
                    break
    if size > max_bytes:
        raise _too_large(max_bytes)

    compacted = envelope[:-2] + b",".join(part for group in parts for part in group) + b"]}"
    logger.info("CodeArts upload history compacted: request_bytes=%d sent_bytes=%d",
                len(raw), len(compacted))
    return compacted


def _too_large(max_bytes: int) -> UpstreamUploadTooLarge:
    return UpstreamUploadTooLarge(
        f"CodeArts request exceeds the {max_bytes}-byte upload budget. "
        "Compact the conversation or reduce recent tool output and attachments.")
