"""Bounded account admission opportunities, not a second capacity semaphore.

Only providers own execution capacity. Tickets contain trusted caller scope and
never acquire an execution lease while waiting. All operations run on one loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from ..config import live
from ..provider.base import UpstreamTurnFailure

T = TypeVar("T")
logger = logging.getLogger(__name__)


class AccountQueueFull(UpstreamTurnFailure):
    """Local waiting budget was exhausted; no upstream attempt occurred."""

    error_code = "account_queue_full"
    status_code = 503

    def __init__(self) -> None:
        super().__init__("account admission queue full",
                         public="account capacity is busy; please retry later")


class AccountQueueTimeout(UpstreamTurnFailure):
    """The original absolute admission deadline elapsed."""

    error_code = "account_queue_timeout"
    status_code = 503

    def __init__(self) -> None:
        super().__init__("account admission wait timed out",
                         public="account capacity wait timed out; please retry later")


@dataclass(eq=False, slots=True)
class _Ticket:
    key_id: str | None
    pool: frozenset[str]
    model: str
    session_id: str | None
    event: asyncio.Event = field(default_factory=asyncio.Event)
    queued: bool = False

    def competes(self, other: _Ticket) -> bool:
        return (self.key_id == other.key_id and self.model == other.model
                and bool(self.pool & other.pool))


class AccountAdmissionQueue:
    """Give competing sessions turns, with independent legal pools unblocked.

    ``try_acquire`` must either return a fully-owned reservation, return None
    without retaining partial gates, or raise. It is the final capacity authority.
    Returned reservations must notify this queue when released. There is also a
    bounded fallback for window expiry, edits, and legacy/global guard releases.
    """

    def __init__(self, timeout_seconds: Any = 60, max_queued_requests: Any = 32,
                 *, clock: Callable[[], float] = time.monotonic) -> None:
        self._timeout = live(timeout_seconds)
        self._limit = live(max_queued_requests)
        self._clock = clock
        self._tickets: list[_Ticket] = []

    @property
    def queued(self) -> int:
        return sum(ticket.queued for ticket in self._tickets)

    def notify(self) -> None:
        """Wake waiters after a release; contains no public identity metrics."""
        for ticket in self._tickets:
            ticket.event.set()

    def _eligible(self, ticket: _Ticket) -> bool:
        for other in self._tickets:
            if other is ticket:
                return True
            if ticket.competes(other):
                return False
        return True

    def _remove(self, ticket: _Ticket, *, granted: bool = False) -> None:
        self._tickets.remove(ticket)
        if granted and ticket.session_id is not None:
            same_session = [other for other in self._tickets
                            if ticket.competes(other)
                            and other.session_id == ticket.session_id]
            self._tickets = [other for other in self._tickets
                             if other not in same_session] + same_session
        self.notify()

    async def acquire(
        self, try_acquire: Callable[[], Awaitable[T | None]], *,
        key_id: str | None, pool: frozenset[str], model: str,
        session_id: str | None = None, deadline: float | None = None,
        wait_hint: Callable[[], float | None] | None = None,
    ) -> T:
        timeout = max(0.0, float(self._timeout() or 0))
        started = self._clock()
        end = started + timeout
        if deadline is not None:
            end = min(end, deadline)
        ticket = _Ticket(key_id, pool, model, session_id)
        self._tickets.append(ticket)
        granted = False
        first = True
        try:
            while True:
                ticket.event.clear()
                if ((not first or (timeout > 0 and deadline is not None))
                        and self._clock() >= end):
                    raise AccountQueueTimeout()
                if self._eligible(ticket):
                    budget = asyncio.timeout(max(0.0, end - self._clock()))
                    try:
                        async with budget:
                            result = await try_acquire()
                    except TimeoutError:
                        if budget.expired():
                            raise AccountQueueTimeout() from None
                        raise
                    if result is not None:
                        granted = True
                        if ticket.queued:
                            logger.info("account_admission_wait_ms=%d",
                                        max(0, int((self._clock() - started) * 1000)))
                        return result
                    # Returning partial gates may notify this same ticket. Such
                    # self-notifications are not a new opportunity (busy loop).
                    # No await occurs between clearing and registering the wait;
                    # an external release during the callback has bounded fallback.
                    ticket.event.clear()
                first = False
                if self._clock() >= end:
                    raise AccountQueueTimeout()
                if not ticket.queued:
                    if self.queued >= max(0, int(self._limit() or 0)):
                        raise AccountQueueFull()
                    ticket.queued = True
                hint = wait_hint() if wait_hint is not None else None
                # Readiness zero is not a reservation. Contention uses a bounded
                # fallback, never a zero-delay polling loop or fresh deadline.
                interval = (min(0.5, max(0.01, hint))
                            if hint is not None and math.isfinite(hint) and hint > 0
                            else 0.5)
                remaining = min(interval, end - self._clock())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ticket.event.wait(), timeout=remaining)
        finally:
            self._remove(ticket, granted=granted)
