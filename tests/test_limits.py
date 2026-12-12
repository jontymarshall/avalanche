import threading

import pytest

from avalanchedb.ingest.limits import RateLimiter, limiter, parse_rate, rate_for, reset_limiters


class FakeClock:
    """A clock that only moves when something sleeps, so the limiter's waits can be read off exactly."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_requests_start_at_least_the_minimum_interval_apart() -> None:
    clock = FakeClock()
    limit = RateLimiter(min_interval=0.5, max_concurrent=1, clock=clock, sleep=clock.sleep)
    starts = []
    for _ in range(4):
        with limit.slot():
            starts.append(clock.now)
    assert starts == pytest.approx([100.0, 100.5, 101.0, 101.5])  # the first goes at once
    assert clock.sleeps == pytest.approx([0.5, 0.5, 0.5])


def test_a_request_after_a_long_gap_does_not_wait() -> None:
    clock = FakeClock()
    limit = RateLimiter(min_interval=0.5, clock=clock, sleep=clock.sleep)
    with limit.slot():
        pass
    clock.now += 10.0
    with limit.slot():
        pass
    assert clock.sleeps == []


def test_no_more_than_the_allowed_requests_run_at_once() -> None:
    limit = RateLimiter(min_interval=0.0, max_concurrent=2)
    lock = threading.Lock()
    running, peak = 0, 0
    release = threading.Event()

    def worker() -> None:
        nonlocal running, peak
        with limit.slot():
            with lock:
                running += 1
                peak = max(peak, running)
            release.wait(timeout=2)
            with lock:
                running -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    threading.Event().wait(0.3)  # let the first two take their slots and the rest queue
    assert peak == 2
    release.set()
    for thread in threads:
        thread.join(timeout=5)
    assert peak == 2 and running == 0


def test_a_slot_is_released_when_the_request_fails() -> None:
    limit = RateLimiter(max_concurrent=1)
    with pytest.raises(RuntimeError), limit.slot():
        raise RuntimeError("request failed")
    with limit.slot():  # would block forever if the slot had leaked
        pass


def test_a_limiter_needs_at_least_one_slot() -> None:
    with pytest.raises(ValueError):
        RateLimiter(max_concurrent=0)


def test_rates_come_from_the_environment_or_the_defaults(monkeypatch) -> None:  # noqa: ANN001
    assert parse_rate("0.5, 2") == (0.5, 2)
    monkeypatch.delenv("AVALANCHEDB_RATE_VIZIER", raising=False)
    assert rate_for("vizier:vizier.nao.ac.jp") == (0.2, 3)
    monkeypatch.setenv("AVALANCHEDB_RATE_VIZIER", "1.5,1")
    assert rate_for("vizier:vizier.nao.ac.jp") == (1.5, 1) and rate_for("vizier:another") == (1.5, 1)
    assert rate_for("simbad") == (0.3, 2) and rate_for("somethingnew:x") == (0.5, 2)


def test_each_service_key_has_its_own_shared_limiter() -> None:
    reset_limiters()
    assert limiter("vizier:a") is limiter("vizier:a")
    assert limiter("vizier:a") is not limiter("vizier:b")
    assert limiter("tap:esa").max_concurrent == 2
    reset_limiters()
