"""Bounded admission for credential maintenance, independent of inference scheduling."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass

logger = logging.getLogger(__name__)


class MaintenanceBusy(RuntimeError):
    """Admission was refused before any upstream request was started."""

    def __init__(self) -> None:
        super().__init__("账号维护队列已满，请稍后重试")


@dataclass(eq=False, slots=True)
class _Job:
    provider: str
    account: str
    kind: str
    ready: asyncio.Future[None]
    active: bool = False


class MaintenanceQueue:
    """One event-loop-owned queue; no worker task per account and no unbounded waiters.

    Admit the oldest runnable item, skipping blocked channels/accounts without consuming
    a slot. Limits are evaluated per admission; lowering them never cancels an active job.
    """

    def __init__(self, concurrency: Callable[[], int] = lambda: 2,
                 per_channel: Callable[[], int] = lambda: 1,
                 backlog: Callable[[], int] = lambda: 1024) -> None:
        self._limits = concurrency, per_channel, backlog
        self._waiting: dict[_Job, None] = {}
        self._active: set[_Job] = set()
        self._channels: Counter[str] = Counter()
        self._accounts: set[str] = set()
        self.pending_probes = 0
        self._completed = 0
        self._rejected = 0
        self._cancelled = 0
        self._next_log = 0.0
        self._next_queue_log = 0.0
        self._had_backlog = False

    @property
    def capacity(self) -> int:
        return self._limits[2]()

    def reject(self, source: str) -> MaintenanceBusy:
        self._rejected += 1
        now = asyncio.get_running_loop().time()
        if now >= self._next_log:
            self._next_log = now + 30
            logger.warning("维护队列已满：入口=%s 等待=%d 运行=%d 累计拒绝=%d",
                           source, len(self._waiting), len(self._active), self._rejected)
        return MaintenanceBusy()

    def note_probe_backlog(self, count: int) -> None:
        self.pending_probes = count
        if count in (0, 1) or count % 100 == 0:
            logger.info("即时额度探测待办：等待=%d 容量=%d", count, self.capacity)

    def admit_waiters(self) -> None:
        limit, channel_limit, _ = self._limits
        maximum, per_channel = limit(), channel_limit()
        blocked_accounts: set[str] = set()
        for job in tuple(self._waiting):
            if len(self._active) >= maximum:
                break
            if job.ready.cancelled():
                # The cancelled caller owns removing its entry in finally.
                continue
            if (job.account in self._accounts or job.account in blocked_accounts
                    or self._channels[job.provider] >= per_channel):
                blocked_accounts.add(job.account)
                continue
            del self._waiting[job]
            job.active = True
            self._active.add(job)
            self._channels[job.provider] += 1
            self._accounts.add(job.account)
            job.ready.set_result(None)

    @asynccontextmanager
    async def slot(self, provider: str, account: str, kind: str) -> AsyncIterator[None]:
        job = _Job(provider, account, kind, asyncio.get_running_loop().create_future())
        was_empty = not self._waiting
        self._waiting[job] = None
        # Admission is synchronous: a runnable job can use a spare channel/global
        # slot even if all waiting places are occupied by blocked channels.
        self.admit_waiters()
        was_queued = not job.active
        if was_queued and len(self._waiting) > self.capacity:
            del self._waiting[job]
            raise self.reject(kind)
        self._had_backlog |= was_queued
        now = asyncio.get_running_loop().time()
        if was_queued and was_empty and now >= self._next_queue_log:
            self._next_queue_log = now + 15
            logger.info("维护任务排队：类型=%s 渠道=%s 等待=%d 运行=%d",
                        kind, provider, len(self._waiting), len(self._active))
        try:
            await job.ready
            yield
        except asyncio.CancelledError:
            self._cancelled += 1
            raise
        finally:
            if job.active:
                self._active.remove(job)
                self._accounts.remove(job.account)
                self._channels[job.provider] -= 1
                if not self._channels[job.provider]:
                    del self._channels[job.provider]
                self._completed += 1
            else:
                del self._waiting[job]
            self.admit_waiters()
            if self._had_backlog and not self._waiting and not self._active:
                self._had_backlog = False
                logger.info("维护队列已清空：累计释放=%d 累计取消=%d",
                            self._completed, self._cancelled)

    def snapshot(self) -> dict:
        waiting = Counter(job.kind for job in self._waiting)
        active = Counter(job.kind for job in self._active)
        return {"waiting": len(self._waiting), "running": len(self._active),
                "concurrency": self._limits[0](), "per_channel": self._limits[1](),
                "capacity": self.capacity, "released": self._completed,
                "pending_probes": self.pending_probes,
                "rejected": self._rejected, "cancelled": self._cancelled,
                "by_kind": {kind: {"waiting": waiting[kind], "running": active[kind]}
                            for kind in sorted(waiting.keys() | active.keys())}}


@asynccontextmanager
async def background_slot(queue: MaintenanceQueue | None, provider: str, account: str,
                          kind: str) -> AsyncIterator[bool]:
    """Background sweeps defer excess work to the next round without blaming the account."""
    # Catch only admission failure, never a failure raised inside the job.
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(queue.slot(provider, account, kind)
                                            if queue is not None else nullcontext())
        except MaintenanceBusy:
            yield False
        else:
            yield True
