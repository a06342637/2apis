"""Optional size and shape comparison. Never persist client text or fingerprints."""

import logging
import os
from typing import Any

from ...compat.openai.request import MAX_OUTPUT_TOKENS
from ...request_context import get_api_key_id
from .tools import output_budget

logger = logging.getLogger(__name__)


def enabled() -> bool:
    key_id = os.getenv("MIORA_DIAGNOSTIC_KEY_ID")
    return bool(key_id) and key_id == get_api_key_id()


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
