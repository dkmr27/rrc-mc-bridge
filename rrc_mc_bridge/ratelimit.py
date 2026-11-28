"""Rate limiting. Excess is dropped, never queued."""

from __future__ import annotations

import time
from collections.abc import Callable


class TokenBucket:
    """`burst` messages straight away, then one more every `interval_s`."""

    def __init__(self, burst: int, interval_s: float, clock: Callable[[], float] = time.monotonic):
        self.capacity = float(burst)
        self.interval_s = float(interval_s)
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()

    def take(self) -> bool:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) / self.interval_s)
        self._last = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False


class DailyCap:
    """At most `cap` messages per UTC day. cap=None means unlimited."""

    def __init__(self, cap: int | None, clock: Callable[[], float] = time.time):
        self.cap = cap
        self._clock = clock
        self._day = None
        self._count = 0

    def take(self) -> bool:
        if self.cap is None:
            return True
        day = int(self._clock() // 86400)
        if day != self._day:
            self._day, self._count = day, 0
        if self._count >= self.cap:
            return False
        self._count += 1
        return True


class Throttle:
    """True at most once per `period_s`; used to keep drop logs from flooding."""

    def __init__(self, period_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.period_s = period_s
        self._clock = clock
        self._next: dict[object, float] = {}

    def ready(self, key: object = None) -> bool:
        now = self._clock()
        if now >= self._next.get(key, 0.0):
            self._next[key] = now + self.period_s
            return True
        return False
