"""按 model / effort 覆盖流式超时（`MODEL_IDLE_TIMEOUT_SECONDS`）。

支持两种输入形态：
- JSON 对象文本：`{"gpt-6-astra|high": 600, "gpt-6-astra:high": 600}`
- 键值列表文本（逗号/分号/换行分隔）：`gpt-6-astra:high=600, deepseek-v4.1-flash|high=300`

规则：
- 键为 `model`、`model|effort` 或 `model:effort`（仅当 `:` 后为已知思考档位时归成 `model|effort`，
  保留如 `qwen3:32b` 之类自带冒号的模型名）；
- 匹配顺序：`model|effort` 精确命中 → `model` → 全局超时；
- 命中覆盖时除覆盖已出帧空闲超时外，若全局首事件超时已开启且小于覆盖值，也同步拉升到覆盖值；
- 写入路径严格校验（非空键、正数且 ≤ 3600 秒），读路径宽容：非法条目忽略并记 warning。
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

logger = logging.getLogger(__name__)

MAX_MODEL_IDLE_TIMEOUT_SECONDS = 3600.0
_KNOWN_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_KV_SPLIT = re.compile(r"[,;\n]+")


def _normalize_key(raw_key: Any) -> tuple[str, str | None]:
    if not isinstance(raw_key, str):
        raise ValueError("键必须是字符串")
    text = raw_key.strip()
    if not text:
        raise ValueError("键不能为空")
    if "|" in text:
        model, _, effort = text.partition("|")
        model = model.strip().lower()
        effort = effort.strip().lower()
        if not model or not effort or "|" in effort:
            raise ValueError(f"键格式应为 model 或 model|effort，收到 {raw_key!r}")
        return f"{model}|{effort}", effort
    if ":" in text:
        head, _, tail = text.rpartition(":")
        effort = tail.strip().lower()
        if effort in _KNOWN_EFFORTS:
            model = head.strip().lower()
            if not model:
                raise ValueError(f"键格式应为 model 或 model|effort，收到 {raw_key!r}")
            return f"{model}|{effort}", effort
    return text.lower(), None


def _normalize_value(raw_value: Any) -> float:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise ValueError(f"值必须是数字，收到 {raw_value!r}")
    value = float(raw_value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"值必须是正数，收到 {raw_value!r}")
    if value > MAX_MODEL_IDLE_TIMEOUT_SECONDS:
        raise ValueError(
            f"值不能超过 {int(MAX_MODEL_IDLE_TIMEOUT_SECONDS)} 秒，收到 {raw_value!r}")
    return value


def _parse_kv_pairs(text: str, *, strict: bool) -> dict[str, float]:
    """解析 `model|effort=300, model:high=600` 形态的键值列表。"""
    parsed: dict[str, float] = {}
    for segment in _KV_SPLIT.split(text):
        item = segment.strip()
        if not item:
            continue
        raw_key, sep, raw_val = item.partition("=")
        try:
            if not sep:
                raise ValueError(f"条目缺少 '='：{item!r}")
            key, _ = _normalize_key(raw_key)
            try:
                numeric = float(raw_val.strip())
            except ValueError as error:
                raise ValueError(f"值必须是数字，收到 {raw_val.strip()!r}") from error
            value = _normalize_value(numeric)
        except ValueError as error:
            if strict:
                raise ValueError(
                    f"model_idle_timeout_seconds 非法：{error}") from error
            logger.warning(
                "忽略非法的 model_idle_timeout_seconds 条目 %r: %s",
                item, error)
            continue
        parsed[key] = value
    return parsed


def parse_model_idle_timeouts(raw: Any, *, strict: bool = False) -> dict[str, float]:
    """JSON / `key=value` 文本（或 dict）→ `{归一化键: 秒数}`；非法项按 strict 拒绝或告警。"""
    if isinstance(raw, dict):
        data: Any = raw
    else:
        text = raw if isinstance(raw, str) else str(raw or "")
        stripped = text.strip()
        if not stripped:
            data = {}
        elif not stripped.startswith(("{", "[")) and "=" in stripped:
            return _parse_kv_pairs(stripped, strict=strict)
        else:
            try:
                data = json.loads(stripped)
            except (TypeError, ValueError) as error:
                if strict:
                    raise ValueError(
                        "model_idle_timeout_seconds 必须是合法 JSON 对象或 "
                        f"model|effort=秒 格式：{error}") from error
                logger.warning("忽略非法的 model_idle_timeout_seconds 配置 %r: %s",
                               raw, error)
                return {}
    if not isinstance(data, dict):
        message = "model_idle_timeout_seconds 必须是 JSON 对象"
        if strict:
            raise ValueError(message)
        logger.warning("忽略非法的 model_idle_timeout_seconds 配置 %r: %s", raw, message)
        return {}
    parsed: dict[str, float] = {}
    for raw_key, raw_value in data.items():
        try:
            key, _ = _normalize_key(raw_key)
            value = _normalize_value(raw_value)
        except ValueError as error:
            if strict:
                raise ValueError(
                    f"model_idle_timeout_seconds 非法：{error}") from error
            logger.warning(
                "忽略非法的 model_idle_timeout_seconds 条目 %r=%r: %s",
                raw_key, raw_value, error)
            continue
        parsed[key] = value
    return parsed


def format_model_idle_timeouts(mapping: dict[str, float]) -> str:
    """映射 → 规范化 JSON 文本（排序键，回显稳定）。"""
    return json.dumps(mapping, ensure_ascii=False, sort_keys=True)


def match_idle_timeout(overrides: dict[str, float], model: str | None,
                       effort: str | None) -> float | None:
    """按 `model|effort` → `model` 查找命中的覆盖值（秒）；未命中返回 None。"""
    if not overrides:
        return None
    normalized_model = (model or "").strip().lower()
    if "@" in normalized_model:
        normalized_model = normalized_model.rpartition("@")[0].strip()
    normalized_effort = effort.strip().lower() if isinstance(effort, str) else ""
    if normalized_model and normalized_effort:
        hit = overrides.get(f"{normalized_model}|{normalized_effort}")
        if hit is not None:
            return hit
    if normalized_model:
        hit = overrides.get(normalized_model)
        if hit is not None:
            return hit
    return None


def resolve_idle_timeout(overrides: dict[str, float], model: str | None,
                         effort: str | None, global_value: float) -> float:
    """按 `model|effort` → `model` → 全局值解析生效的空闲超时（秒）。"""
    hit = match_idle_timeout(overrides, model, effort)
    return global_value if hit is None else hit
