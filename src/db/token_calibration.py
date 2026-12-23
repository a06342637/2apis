"""按 (渠道, 模型) 校准上下文压缩的 token 估算系数（issue #331）。

`engine/compress.py` 的 `estimate_tokens` 是纯启发式静态权重（中文 1.0 / 数字 0.33 /
其他 0.25），不同模型 tokenizer 的中文切分差异能到 1-2 token/字。`usage_events.input_tokens`
是上游返回的真实值，同一行旁路记下当时发往上游的估算值 `input_tokens_estimate`，
两者比值的中位数就是该渠道该模型的真实校准系数（样本不足回退 1.0，钳制 [0.8, 2.0]）。
"""

from __future__ import annotations

import logging
import math
import sqlite3
import statistics
import time
from collections.abc import Callable

from ..provider.naming import normalize_model_key

logger = logging.getLogger(__name__)

OBSERVATION_WINDOW_SECONDS = 7 * 24 * 3600
SNAPSHOT_TTL_SECONDS = 600.0
MIN_SAMPLES = 20
MIN_FACTOR = 0.8
MAX_FACTOR = 2.0
MAX_ROWS_PER_PROVIDER = 2000


class TokenCalibrationRepository:
    """`usage_events` 里真实 `input_tokens / input_tokens_estimate` 的中位数。"""

    def __init__(self, db, *, window: int = OBSERVATION_WINDOW_SECONDS,
                 ttl: float = SNAPSHOT_TTL_SECONDS,
                 min_samples: int = MIN_SAMPLES,
                 now_fn: Callable[[], float] = time.monotonic,
                 time_fn: Callable[[], float] = time.time) -> None:
        self._db = db
        self._window = window
        self._ttl = ttl
        self._min_samples = min_samples
        self._now = now_fn
        self._time = time_fn
        self._snapshot: dict[str, tuple[float, dict[tuple[str, str], float]]] = {}

    def invalidate(self, provider_id: str | None = None) -> None:
        """丢弃快照；`provider_id=None` 清全部。"""
        if provider_id is None:
            self._snapshot.clear()
        else:
            self._snapshot.pop(provider_id, None)

    def factor(self, provider_id: str, model: str) -> float:
        """该 (渠道, 模型) 的校准系数；无样本 / 异常时返回 1.0。"""
        snapshot = self._snapshot.get(provider_id)
        moment = self._now()
        if snapshot is None or moment - snapshot[0] >= self._ttl:
            try:
                factors = self._query(provider_id)
            except sqlite3.Error as error:
                logger.warning("token 校准查询失败（provider=%s）: %s",
                               provider_id, error)
                return 1.0
            snapshot = (moment, factors)
            self._snapshot[provider_id] = snapshot
        key = (provider_id, normalize_model_key(model))
        value = snapshot[1].get(key)
        if value is None or not math.isfinite(value) or value <= 0:
            return 1.0
        return min(max(value, MIN_FACTOR), MAX_FACTOR)

    def _query(self, provider_id: str) -> dict[tuple[str, str], float]:
        since = int(self._time()) - self._window
        rows = self._db.connect().execute(
            "SELECT model, input_tokens, input_tokens_estimate FROM usage_events "
            "WHERE ts >= ? AND provider = ? AND ok = 1 "
            "AND input_tokens IS NOT NULL AND input_tokens > 0 "
            "AND input_tokens_estimate IS NOT NULL AND input_tokens_estimate > 0 "
            "ORDER BY ts DESC LIMIT ?",
            (since, provider_id, MAX_ROWS_PER_PROVIDER)).fetchall()
        buckets: dict[tuple[str, str], list[float]] = {}
        for row in rows:
            key = (provider_id, normalize_model_key(row["model"]))
            buckets.setdefault(key, []).append(
                float(row["input_tokens"]) / float(row["input_tokens_estimate"]))
        return {key: statistics.median(values)
                for key, values in buckets.items()
                if len(values) >= self._min_samples}
