"""Internal, request-owned provider capacity leases (never supplied by API payloads)."""

from __future__ import annotations

import copy
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class Lifetime(Protocol):
    @property
    def closed(self) -> bool: ...

    def close(self) -> None: ...


class DirectLifetime:
    """Direct provider callers have no executor guards, but share the same lease path."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@dataclass(frozen=True, slots=True)
class Readiness:
    capacity_key: str
    running: int
    wait_seconds: float | None
    reason: str = ""
    generation: object = None


class IdentityCache:
    """Short-lived, bounded hints only; acquisition always checks the supplied credential."""

    def __init__(self, limit: int = 1024, ttl: float = 1.0) -> None:
        self.limit = limit
        self.ttl = ttl
        self._values: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def get(self, cid: str) -> str | None:
        item = self._values.get(cid)
        if item is None:
            return None
        if item[0] <= time.monotonic():
            self.invalidate(cid)
            return None
        self._values.move_to_end(cid)
        return item[1]

    def put(self, cid: str, identity: str) -> None:
        self._values[cid] = (time.monotonic() + self.ttl, identity)
        self._values.move_to_end(cid)
        while len(self._values) > self.limit:
            self._values.popitem(last=False)

    def invalidate(self, cid: str) -> None:
        self._values.pop(cid, None)


class ProviderAdmission:
    """A synchronous idempotent cleanup boundary for all gates owned by one request."""

    def __init__(self, provider_id: str, capacity_key: str, credential_data: dict,
                 lifetime: Lifetime, state: Any = None) -> None:
        self.provider_id = provider_id
        self.capacity_key = capacity_key
        self.credential_data = copy.deepcopy(credential_data)
        self.lifetime = lifetime
        self.state = state
        self._started = False
        self._gates: list[Callable[[], None]] = []
        self._callbacks: list[Callable[[], None]] = []
        self.released = False

    def __del__(self) -> None:
        # A live reader strongly owns its handle; only orphaned or completed handles reach GC.
        # Also tolerate construction failing before cleanup fields were initialized.
        if not getattr(self, "released", True):
            self.release()

    def add_gate(self, release: Callable[[], None]) -> None:
        if self.released:
            release()
        else:
            self._gates.append(release)

    def add_release_callback(self, callback: Callable[[], None]) -> None:
        if self.released:
            callback()
        else:
            self._callbacks.append(callback)

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        try:
            for release in reversed(self._gates):
                self._call(release)
        finally:
            self._gates.clear()
            self._call(self.lifetime.close)
            for callback in self._callbacks:
                self._call(callback)
            self._callbacks.clear()

    @staticmethod
    def _call(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as error:
            # Observers may contain credential/upstream text; log the class, never its payload.
            # A broken observer must not strand other capacity gates or lifetime guards.
            logger.warning("Provider admission cleanup callback failed (%s)", type(error).__name__)

    def finish_stream(self) -> None:
        """A continuation may reuse the same lease, but never in overlapping readers."""
        self._started = False

    def claim(self) -> None:
        if self.released or self.lifetime.closed or self._started:
            raise ValueError("provider admission is closed or already consumed")
        self._started = True
