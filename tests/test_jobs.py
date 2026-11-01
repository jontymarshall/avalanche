import threading
import time

import pytest

from stardb.db import init_db, make_engine, make_session_factory
from stardb.jobs import JobManager, job_workers


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'jobs.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


def wait_for(condition, seconds: float = 5.0) -> None:  # noqa: ANN001
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_a_running_job_reports_progress_and_clears_it_when_done(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory)
    reached, release = threading.Event(), threading.Event()

    def work(session, progress):  # noqa: ANN001, ANN202
        progress("3 of 22 catalogs (allwise)")
        reached.set()
        release.wait(timeout=5)
        return "22 catalogs: 22 matched", "HD 1"

    job = manager.submit("fetch", "HD 1", work)
    assert reached.wait(timeout=5)
    assert (
        manager.get(job.id).status == "running"
        and manager.get(job.id).progress == "3 of 22 catalogs (allwise)"
    )
    release.set()
    wait_for(lambda: manager.get(job.id).status == "done")
    done = manager.get(job.id)
    assert done.progress == "" and done.message == "22 catalogs: 22 matched" and done.star == "HD 1"
    assert "progress" in done.as_dict()
    manager.shutdown()


def test_jobs_run_a_limited_number_at_a_time(factory, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("STARDB_JOB_WORKERS", "2")
    manager = JobManager(factory)
    lock = threading.Lock()
    running, peak = 0, 0
    release = threading.Event()

    def work(session, progress):  # noqa: ANN001, ANN202
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        release.wait(timeout=5)
        with lock:
            running -= 1
        return "ok", None

    jobs = [manager.submit("fetch", f"HD {n}", work) for n in range(5)]
    wait_for(lambda: peak == 2)
    time.sleep(0.2)
    assert (
        peak == 2 and sum(manager.get(j.id).status == "queued" for j in jobs) == 3
    )  # the rest wait their turn
    release.set()
    wait_for(lambda: all(manager.get(j.id).status == "done" for j in jobs))
    manager.shutdown()


def test_the_worker_count_comes_from_the_environment(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("STARDB_JOB_WORKERS", raising=False)
    assert job_workers() == 2
    monkeypatch.setenv("STARDB_JOB_WORKERS", "5")
    assert job_workers() == 5
    monkeypatch.setenv("STARDB_JOB_WORKERS", "lots")
    assert job_workers() == 2
    monkeypatch.setenv("STARDB_JOB_WORKERS", "0")
    assert job_workers() == 1
