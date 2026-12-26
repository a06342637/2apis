"""冷却到期半开探测：稳定 owner 与唯一 token 防止长流/旧请求串释放。

旧 key-only 接口保留 TTL；新 owner 活跃时不按时长失效，manager 仅持弱引用。
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field

from .inflight import RequestLifetime

__all__ = ["PROBE_TTL_SECONDS", "HalfOpenGuard", "ProbeLease"]

PROBE_TTL_SECONDS = 600.0
RECOVERED_TTL_SECONDS = 120.0


@dataclass(eq=False)
class ProbeLease:
    """半开探测的唯一句柄；晚到的 confirm/release 不影响新探测。"""

    key: tuple[str, str]
    started: float
    _owner: weakref.ReferenceType[RequestLifetime] | None = field(repr=False)
    _guard: HalfOpenGuard = field(repr=False)
    released: bool = False

    def release(self) -> None:
        self._guard.release(self)

    def confirm(self) -> None:
        self._guard.confirm(self)


class HalfOpenGuard:
    """每个 (credential_id, scope) 同时至多一个探测。"""

    def __init__(self, *, ttl: float = PROBE_TTL_SECONDS,
                 recovered_ttl: float = RECOVERED_TTL_SECONDS,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._recovered_ttl = recovered_ttl
        self._now = now
        self._probing: dict[tuple[str, str], ProbeLease] = {}
        self._recovered: dict[tuple[str, str], float] = {}

    def _live(self, key: tuple[str, str]) -> bool:
        lease = self._probing.get(key)
        if lease is None:
            return False
        if lease._owner is None:
            alive = self._now() - lease.started < self._ttl
        else:
            owner = lease._owner()
            alive = owner is not None and not owner.closed
        if not alive:
            self._probing.pop(key, None)
            lease.released = True
        return alive

    def acquired(self, key: tuple[str, str]) -> bool:
        return self._live(key)

    def recovered(self, key: tuple[str, str]) -> bool:
        at = self._recovered.get(key)
        if at is None:
            return False
        if self._now() - at >= self._recovered_ttl:
            self._recovered.pop(key, None)
            return False
        return True

    def try_acquire(self, key: tuple[str, str], *,
                    owner: RequestLifetime) -> ProbeLease | None:
        if self._live(key):
            return None
        lease = ProbeLease(key, self._now(), weakref.ref(owner), self)
        self._probing[key] = lease
        return lease

    def acquire(self, key: tuple[str, str]) -> bool:
        if self._live(key):
            return False
        self._probing[key] = ProbeLease(key, self._now(), None, self)
        return True

    def _take(self, token_or_key: ProbeLease | tuple[str, str]) -> tuple[str, str] | None:
        if isinstance(token_or_key, ProbeLease):
            lease = token_or_key
            key = lease.key
            if lease._guard is not self or self._probing.get(key) is not lease:
                return None
            if not self._live(key):
                return None
        else:
            key = token_or_key
            lease = self._probing.get(key)
            if lease is not None and lease._owner is not None:
                return None
        self._probing.pop(key, None)
        if lease is not None:
            lease.released = True
        return key

    def confirm(self, token_or_key: ProbeLease | tuple[str, str]) -> None:
        key = self._take(token_or_key)
        if key is not None:
            self._recovered[key] = self._now()

    def release(self, token_or_key: ProbeLease | tuple[str, str]) -> None:
        self._take(token_or_key)

    def reset(self, credential_id: str, scope: str) -> None:
        self._recovered.pop((credential_id, scope), None)
