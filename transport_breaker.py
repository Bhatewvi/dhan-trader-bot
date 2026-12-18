"""Non-blocking circuit breaker for transient market-data request cycles."""

import logging
import random
import threading
import time

logger = logging.getLogger("scalping_bot")


class TransportBreaker:
    def __init__(self):
        self._lock = threading.Lock()
        self.state = "CLOSED"
        self.failures = 0
        self.retry_at = 0.0

    def allow_request(self):
        with self._lock:
            if self.state == "OPEN":
                if time.monotonic() < self.retry_at:
                    return False
                self.state = "HALF_OPEN"
                logger.info("PAPER_TRANSPORT status=DEGRADED state=HALF_OPEN")
                return True
            return self.state == "CLOSED"

    def record_success(self):
        with self._lock:
            recovering = self.state != "CLOSED"
            self.state = "CLOSED"
            self.failures = 0
            self.retry_at = 0.0
            if recovering:
                logger.info("PAPER_TRANSPORT status=RECOVERED state=CLOSED")

    def record_failure(self):
        with self._lock:
            self._record_failure()

    def _record_failure(self):
        self.failures += 1
        if self.state == "HALF_OPEN" or self.failures >= 3:
            delay = min(60.0, 15.0 * 2 ** min(2, max(0, self.failures - 3)))
            delay = min(60.0, delay + random.uniform(0.0, 1.0))
            self.retry_at = time.monotonic() + delay
            self.state = "OPEN"
            logger.warning(
                "PAPER_TRANSPORT status=DEGRADED state=OPEN retry_after_seconds=%.1f",
                delay,
            )

    def record_non_transient_failure(self):
        with self._lock:
            if self.state == "HALF_OPEN":
                self._record_failure()
