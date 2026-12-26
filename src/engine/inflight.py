"""凭证级在途计数；新请求使用稳定 owner 与唯一租约，旧接口保留 TTL。

同步准入只在单个事件循环内调用。Tracker 不保活请求 owner：实际上游 reader
必须强持有 RequestLifetime，直到上游已关闭。活跃请求绝不因 600 秒 TTL 被回收。
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field

__all__ = [
    "LEASE_TTL_SECONDS", "InflightGuard", "InflightLease", "InflightTracker",
    "RequestLifetime",
]

LEASE_TTL_SECONDS = 600.0


class RequestLifetime:
    """跨取帧 Task 的稳定请求身份；关闭仅表示实际上游已经结束。"""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@dataclass(eq=False)
class InflightLease:
    """只能释放本人租约的句柄；不能用 credential ID 替代其所有权。"""

    credential_id: str
    started: float
    _owner: weakref.ReferenceType[RequestLifetime] | None = field(repr=False)
    _tracker: InflightTracker = field(repr=False)
    released: bool = False

    def release(self) -> None:
        self._tracker.release(self)


class InflightTracker:
    """按凭证统计租约，ownerless 旧调用仍按 TTL 回收。"""

    def __init__(self, *, ttl: float = LEASE_TTL_SECONDS,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._now = now
        self._leases: dict[str, list[InflightLease]] = {}

    def _live(self, credential_id: str, now: float) -> list[InflightLease]:
        leases = self._leases.get(credential_id)
        if not leases:
            return []
        live = []
        for lease in leases:
            if lease._owner is None:
                alive = now - lease.started < self._ttl
            else:
                owner = lease._owner()
                alive = owner is not None and not owner.closed
            if alive:
                live.append(lease)
            else:
                lease.released = True
        if live:
            self._leases[credential_id] = live
        else:
            self._leases.pop(credential_id, None)
        return live

    def count(self, credential_id: str) -> int:
        return len(self._live(credential_id, self._now()))

    def total(self) -> int:
        now = self._now()
        return sum(len(self._live(cid, now)) for cid in list(self._leases))

    def acquire(self, credential_id: str, *,
                owner: RequestLifetime | None = None) -> InflightLease:
        now = self._now()
        live = self._live(credential_id, now)
        lease = InflightLease(credential_id, now,
                              None if owner is None else weakref.ref(owner), self)
        live.append(lease)
        self._leases[credential_id] = live
        return lease

    def release(self, lease_or_legacy_cid: InflightLease | str) -> None:
        if isinstance(lease_or_legacy_cid, InflightLease):
            lease = lease_or_legacy_cid
            if lease._tracker is not self or lease.released:
                return
            cid = lease.credential_id
            leases = self._leases.get(cid, [])
            if lease not in leases:
                return
        else:
            cid = lease_or_legacy_cid
            leases = self._leases.get(cid, [])
            # 旧调用只可释放 ownerless 租约，不能误释放新的请求。
            lease = next((item for item in reversed(leases) if item._owner is None), None)
            if lease is None:
                return
        leases.remove(lease)
        lease.released = True
        if not leases:
            self._leases.pop(cid, None)


class InflightGuard:
    """动态凭证上限；不限时仍登记，供调度的最少连接负载键使用。"""

    def __init__(self, limit_source: Callable[[], int],
                 *, tracker: InflightTracker | None = None) -> None:
        self._limit_source = limit_source
        self._tracker = tracker or InflightTracker()

    @property
    def limit(self) -> int:
        value = int(self._limit_source())
        return value if value > 0 else 0

    def count(self, credential_id: str) -> int:
        return self._tracker.count(credential_id)

    def total(self) -> int:
        return self._tracker.total()

    def blocked(self, credential_id: str) -> bool:
        limit = self.limit
        if limit <= 0:
            return False
        return self._tracker.count(credential_id) >= limit

    def acquire(self, credential_id: str, *,
                owner: RequestLifetime | None = None) -> InflightLease:
        return self._tracker.acquire(credential_id, owner=owner)

    def release(self, lease_or_legacy_cid: InflightLease | str) -> None:
        self._tracker.release(lease_or_legacy_cid)
