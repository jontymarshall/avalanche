"""Settings for a copy of Avalanche that anyone on the internet can reach.

`AVALANCHEDB_PUBLIC=1` (set by `deploy/docker-compose.yml`) turns on the public mode:

- the API and dashboard refuse to start without a long AVALANCHEDB_SECRET_KEY and at least one account or API
  token, and never treat a caller as an administrator for lack of them;
- sign-in cookies are sent over HTTPS only, and the API's /docs pages are off;
- the client's address is taken from the reverse proxy's X-Forwarded-For header, and requests from one
  address are limited (AVALANCHEDB_RATE_LIMIT a minute).

It assumes a reverse proxy that serves HTTPS is the only thing that can reach the two ports from outside.
"""

import os
import threading
import time

PUBLIC_VARIABLE = "AVALANCHEDB_PUBLIC"
MIN_SECRET_LENGTH = 32
DEFAULT_REQUESTS_PER_MINUTE = 600  # per address; an open page asks a few things every minute
LOOPBACK = ("127.0.0.1", "::1", "localhost")
MAX_TRACKED_KEYS = 10_000  # a flood of new names or addresses cannot grow the memory without bound


def is_public() -> bool:
    """True when AVALANCHEDB_PUBLIC=1."""
    return os.environ.get(PUBLIC_VARIABLE) == "1"


def public_problems(has_accounts_or_tokens: bool) -> list[str]:
    """What stops this configuration from being safe to publish (empty when nothing does)."""
    problems = []
    secret = os.environ.get("AVALANCHEDB_SECRET_KEY") or ""
    if len(secret) < MIN_SECRET_LENGTH:
        problems.append(f"set AVALANCHEDB_SECRET_KEY to at least {MIN_SECRET_LENGTH} random characters")
    if os.environ.get("AVALANCHEDB_ALLOW_OPEN") == "1":
        problems.append("unset AVALANCHEDB_ALLOW_OPEN (or set it to 0)")
    if not has_accounts_or_tokens:
        problems.append("make an account first: python -m avalanchedb.auth add-user <name> admin")
    return problems


def requests_per_minute() -> int:
    """AVALANCHEDB_RATE_LIMIT: requests one address may make in a minute (default 600, 0 turns it off)."""
    try:
        return max(int(os.environ.get("AVALANCHEDB_RATE_LIMIT") or DEFAULT_REQUESTS_PER_MINUTE), 0)
    except ValueError:
        return DEFAULT_REQUESTS_PER_MINUTE


class SlidingWindow:
    """Counts events per key over the last `seconds`. Safe to use from several threads; memory is bounded."""

    def __init__(self, limit: int, seconds: float) -> None:
        self.limit, self.seconds = limit, seconds
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def add(self, key: str, now: float | None = None) -> bool:
        """Record an event for `key`; False (and not recorded) when the key has already reached the limit."""
        now = time.time() if now is None else now
        with self._lock:
            recent = [t for t in self._events.pop(key, []) if now - t < self.seconds]
            allowed = len(recent) < self.limit
            if allowed:
                recent.append(now)
            if len(self._events) >= MAX_TRACKED_KEYS:  # the key longest without an event makes room
                del self._events[next(iter(self._events))]
            self._events[key] = recent
            return allowed

    def take_back(self, key: str) -> None:
        """Remove the latest event of `key` (it turned out not to count)."""
        with self._lock:
            if self._events.get(key):
                self._events[key].pop()

    def forget(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


class LoginThrottle:
    """Slows password guessing: within five minutes, a few attempts for one name from one address, more from
    one address over all names, and more again for one name over all addresses (guessing spread over many
    machines). A successful sign-in clears the count for that name and is not counted against the address."""

    def __init__(
        self, per_name_and_address: int = 5, per_address: int = 20, per_name: int = 50, seconds: float = 300
    ) -> None:
        self._pair = SlidingWindow(per_name_and_address, seconds)
        self._address = SlidingWindow(per_address, seconds)
        self._name = SlidingWindow(per_name, seconds)

    def attempt(self, name: str, address: str) -> bool:
        """Count an attempt; False when this one must be refused. Counted before the password is checked,
        so many attempts sent at once cannot all get through."""
        return self._address.add(address) and self._pair.add(f"{address}\n{name}") and self._name.add(name)

    def succeeded(self, name: str, address: str) -> None:
        self._address.take_back(address)
        self._pair.forget(f"{address}\n{name}")
        self._name.forget(name)
