"""CodeBuddy 11153「对话必须以 user 消息结尾」的请求级抢救（有界按凭证 LRU + 单次 paced）。"""

from __future__ import annotations

import copy
from collections import OrderedDict
from typing import Any

from ...provider.base import Event, business_codes

_AFTER_TOOLS_CODE = 11153
_AFTER_TOOLS_PHRASE = "must end with a user message"
_EMPTY_ASSISTANT: dict[str, str] = {"role": "assistant", "content": ""}

AFTER_TOOLS_MODEL_LIMIT = 256
_AFTER_TOOLS_MODELS: dict[str, OrderedDict[str, None]] = {}


def _bucket_key(credential_key: object) -> str:
    """凭证键归一：非字符串 / 空白归入进程级默认桶 ""。"""
    return credential_key.strip() if isinstance(credential_key, str) else ""


def is_after_tools_refusal(error: object) -> bool:
    """响应 / 事件 / 错误文本是否表示 11153「must end with a user message」。"""
    if isinstance(error, Event):
        if error.error_code == _AFTER_TOOLS_CODE:
            return True
        message = error.error_message or ""
        return _AFTER_TOOLS_PHRASE in message.lower()
    if isinstance(error, (bytes, bytearray)):
        text = bytes(error).decode("utf-8", errors="replace")
    elif isinstance(error, str):
        text = error
    else:
        body = getattr(error, "body", None)
        if isinstance(body, (bytes, bytearray)):
            text = bytes(body).decode("utf-8", errors="replace")
        else:
            text = str(error)
    if _AFTER_TOOLS_CODE in business_codes(text):
        return True
    return _AFTER_TOOLS_PHRASE in text.lower()


def _role(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    role = message.get("role")
    return role.strip().lower() if isinstance(role, str) else ""


def repair_after_tools(payload: Any) -> dict[str, Any] | None:
    """在工具结果与尾部 user 之间插入空 assistant；形态不符返回 None。"""
    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    index = len(messages) - 1
    while index >= 0 and _role(messages[index]) == "user":
        index -= 1
    if index == len(messages) - 1 or index < 0:
        return None
    if _role(messages[index]) != "tool":
        return None
    fixed = copy.deepcopy(payload)
    fixed["messages"].insert(index + 1, dict(_EMPTY_ASSISTANT))
    return fixed


def remember_after_tools(model: object, credential_key: object = None) -> None:
    """在凭证桶里记住需要该修复的模型（空白忽略，超上限 LRU 淘汰）。"""
    if not isinstance(model, str):
        return
    name = model.strip()
    if not name:
        return
    bucket = _AFTER_TOOLS_MODELS.setdefault(_bucket_key(credential_key), OrderedDict())
    bucket.pop(name, None)
    bucket[name] = None
    while len(bucket) > AFTER_TOOLS_MODEL_LIMIT:
        bucket.popitem(last=False)


def apply_remembered_after_tools(model: object, payload: Any,
                                 credential_key: object = None) -> Any:
    """该凭证已记住的模型先尝试修复；未记住 / 形态不符原样返回。"""
    if not isinstance(model, str):
        return payload
    name = model.strip()
    bucket = _AFTER_TOOLS_MODELS.get(_bucket_key(credential_key))
    if bucket is None or name not in bucket:
        return payload
    bucket.move_to_end(name)
    fixed = repair_after_tools(payload)
    return payload if fixed is None else fixed


def _reset_after_tools_memory() -> None:
    """清空全部凭证桶的模型记忆（测试用）。"""
    _AFTER_TOOLS_MODELS.clear()
