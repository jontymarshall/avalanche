"""Rate limits for the services the ingest talks to (SIMBAD, each VizieR mirror, each TAP archive).

Several stars fetch at once (background jobs) and each fetch queries many catalogs at once, so every
request goes through the limiter of its service:

    with limiter("vizier:vizier.nao.ac.jp").slot():
        ...request...

A limiter holds back requests so that at most `max_concurrent` run at once and no two start within
`min_interval` seconds of each other. The defaults are polite for the public servers; override one with an
environment variable, e.g. AVALANCHEDB_RATE_VIZIER="0.5,2" (min interval in seconds, max concurrent).
The service key is "simbad", "vizier:<host>" or "tap:<host>"; the variable is named after the part before
the colon.
"""

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

DEFAULT_RATES: dict[str, tuple[float, int]] = {
    "simbad": (0.3, 2),
    "vizier": (0.2, 3),
    "tap": (0.5, 2),
}
FALLBACK_RATE = (0.5, 2)


class RateLimiter:
    """At most `max_concurrent` requests at once, and starts at least `min_interval` seconds apart."""

    def __init__(
        self,
        min_interval: float = 0.0,
        max_concurrent: int = 1,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self.min_interval = min_interval
        self.max_concurrent = max_concurrent
        self._clock, self._sleep = clock, sleep
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._lock = threading.Lock()
        self._next_start = 0.0

    def _wait_for_turn(self) -> None:
        """Reserve the next start time, then sleep until it comes."""
        with self._lock:
            now = self._clock()
            start = max(now, self._next_start)
            self._next_start = start + self.min_interval
        if start > now:
            self._sleep(start - now)

    @contextmanager
    def slot(self) -> Iterator[None]:
        """Hold a concurrency slot (and wait for this request's turn) while the request runs."""
        self._slots.acquire()
        try:
            self._wait_for_turn()
            yield
        finally:
            self._slots.release()


_limiters: dict[str, RateLimiter] = {}
_registry_lock = threading.Lock()


def parse_rate(text: str) -> tuple[float, int]:
    """ "0.5,2" -> (0.5, 2); raises ValueError for anything else."""
    interval, concurrent = (part.strip() for part in text.split(","))
    return float(interval), int(concurrent)


def rate_for(service: str) -> tuple[float, int]:
    """(min interval, max concurrent) for a service key, from the environment or the defaults."""
    family = service.split(":", 1)[0]
    configured = os.environ.get(f"AVALANCHEDB_RATE_{family.upper()}")
    if configured:
        return parse_rate(configured)
    return DEFAULT_RATES.get(family, FALLBACK_RATE)


def limiter(service: str) -> RateLimiter:
    """The shared limiter of a service key ("simbad", "vizier:<host>", "tap:<host>"), made on first use."""
    with _registry_lock:
        if service not in _limiters:
            interval, concurrent = rate_for(service)
            _limiters[service] = RateLimiter(interval, concurrent)
        return _limiters[service]


def reset_limiters() -> None:
    """Forget all limiters (they are made again from the current settings); for tests."""
    with _registry_lock:
        _limiters.clear()
