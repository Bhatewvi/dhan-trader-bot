"""Transport-fault classification, backoff, and feed-health gating for the equity feed.

Nothing here touches the network, the shared rate-limit state, or any file, so it
cannot affect the index runners that live in other processes.
"""

import errno
import random
import socket
import threading
import time
from typing import Callable, Optional

TRANSIENT = "TRANSIENT"
UNEXPECTED = "UNEXPECTED"

HEALTHY = "HEALTHY"
DEGRADED = "DEGRADED"
STALE = "STALE"

WINERROR_SEMAPHORE_TIMEOUT = 121
WSAHOST_NOT_FOUND = 11001
_TRANSIENT_NAMES = {
    "ConnectionClosed",
    "ConnectionClosedError",
    "ConnectionClosedOK",
    "TransientAuthError",
}


def _chain(error: BaseException):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def classify_feed_error(error: BaseException) -> str:
    """Return TRANSIENT for transport/DNS faults that are safe to retry."""
    for item in _chain(error):
        if isinstance(item, (TimeoutError, ConnectionError, socket.gaierror)):
            return TRANSIENT
        if isinstance(item, OSError) and (
            getattr(item, "winerror", None) == WINERROR_SEMAPHORE_TIMEOUT
            or item.errno in (WINERROR_SEMAPHORE_TIMEOUT, WSAHOST_NOT_FOUND)
            or item.errno in (errno.ETIMEDOUT, errno.ECONNRESET, errno.EHOSTUNREACH)
        ):
            return TRANSIENT
        if any(cls.__name__ in _TRANSIENT_NAMES for cls in type(item).__mro__):
            return TRANSIENT
    return UNEXPECTED


def backoff_delay(
    attempt: int,
    base: float,
    cap: float,
    *,
    jitter: float = 0.5,
    rng: Optional[Callable[[], float]] = None,
) -> float:
    """Exponential backoff bounded by ``cap``; jitter only ever shortens the delay."""
    if base <= 0 or cap <= 0:
        return 0.0
    ceiling = min(cap, base * (2 ** min(max(attempt, 0), 32)))
    draw = (rng or random.random)()
    return ceiling * (1.0 - jitter * min(max(draw, 0.0), 1.0))


class FeedHealth:
    """Thread-safe feed state: HEALTHY, DEGRADED (faulted), or STALE (silent)."""

    def __init__(
        self,
        stale_after_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.stale_after_seconds = stale_after_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._last_packet: Optional[float] = None
        self._fault: Optional[str] = None
        self.reconnects = 0

    def record_packet(self) -> None:
        """Note a validated quote; this never clears a transport fault."""
        with self._lock:
            self._last_packet = self._clock()

    def record_recovery(self) -> None:
        """Called by the transport once a fresh connection has delivered data."""
        with self._lock:
            self._fault = None

    def record_fault(self, reason: str) -> None:
        with self._lock:
            self._fault = reason
            self.reconnects += 1

    @property
    def fault(self) -> Optional[str]:
        with self._lock:
            return self._fault

    def state(self) -> str:
        with self._lock:
            if self._fault is not None:
                return DEGRADED
            if (
                self._last_packet is None
                or self._clock() - self._last_packet > self.stale_after_seconds
            ):
                return STALE
            return HEALTHY

    def entries_allowed(self) -> bool:
        return self.state() == HEALTHY
