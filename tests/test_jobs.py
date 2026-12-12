import threading
import time

import pytest
from test_api import DeferredExecutor, InlineExecutor

from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import INTERRUPTED, JobManager, job_workers, jobs_session_factory
from avalanchedb.models import JobRecord, Star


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
    monkeypatch.setenv("AVALANCHEDB_JOB_WORKERS", "2")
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
    monkeypatch.delenv("AVALANCHEDB_JOB_WORKERS", raising=False)
    assert job_workers() == 2
    monkeypatch.setenv("AVALANCHEDB_JOB_WORKERS", "5")
    assert job_workers() == 5
    monkeypatch.setenv("AVALANCHEDB_JOB_WORKERS", "lots")
    assert job_workers() == 2
    monkeypatch.setenv("AVALANCHEDB_JOB_WORKERS", "0")
    assert job_workers() == 1


def test_jobs_are_kept_in_the_database_with_who_started_them(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, InlineExecutor())
    job = manager.submit("fetch", "HD 1", lambda session, progress: ("ok", "HD 1"), "ana")
    assert (job.status, job.submitted_by, job.star) == ("done", "ana", "HD 1")
    assert job.created_at and job.started_at and job.finished_at

    restarted = JobManager(factory, InlineExecutor())  # a new server on the same database
    again = restarted.get(job.id)
    assert again == job and [j.id for j in restarted.recent()] == [job.id]
    with factory() as session:
        row = session.get(JobRecord, job.id)
        assert row.submitted_by == "ana" and row.action == "fetch" and row.status == "done"


def test_a_failed_job_keeps_its_error(factory) -> None:  # noqa: ANN001
    def broken(session, progress):  # noqa: ANN001, ANN202
        raise RuntimeError("SIMBAD is down")

    job = JobManager(factory, InlineExecutor()).submit("fetch", "HD 1", broken)
    assert (
        job.status == "failed"
        and job.message == "RuntimeError: SIMBAD is down"
        and job.submitted_by == "anonymous"
    )


def test_jobs_left_over_from_a_stopped_server_are_marked_failed(factory) -> None:  # noqa: ANN001
    waiting = JobManager(factory, DeferredExecutor())
    queued = waiting.submit("fetch", "HD 1", lambda s, p: ("ok", None))
    running = waiting.submit("fit", "HD 2", lambda s, p: ("ok", None))
    waiting._update(running.id, status="running")
    finished = JobManager(factory, InlineExecutor()).submit("fetch", "HD 3", lambda s, p: ("ok", None))

    restarted = JobManager(factory, DeferredExecutor())
    assert restarted.recover_interrupted() == 2
    for job_id in (queued.id, running.id):
        job = restarted.get(job_id)
        assert job.status == "failed" and job.message == INTERRUPTED and job.finished_at
    assert restarted.get(finished.id).status == "done"
    assert restarted.recover_interrupted() == 0
    # the same request can be made again: the leftover job no longer counts as running
    assert restarted.submit("fetch", "HD 1", lambda s, p: ("ok", None)).id != queued.id


def test_a_repeated_request_returns_the_active_job_whoever_asks(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, DeferredExecutor())
    first = manager.submit("fetch", "HD 1", lambda s, p: ("ok", None), "ana")
    second = manager.submit("fetch", "hd  1", lambda s, p: ("ok", None), "bo")
    assert second.id == first.id and second.submitted_by == "ana"
    assert manager.submit("fit", "HD 1", lambda s, p: ("ok", None), "bo").id != first.id  # another action


def test_submitting_while_another_job_holds_the_write_lock_still_works(factory) -> None:  # noqa: ANN001
    """A running job's own session may have written without committing; queueing another must not hang."""
    manager = JobManager(factory, jobs_factory=jobs_session_factory(factory.kw["bind"], factory))
    holding, release = threading.Event(), threading.Event()

    def writer(session, progress):  # noqa: ANN001, ANN202
        session.add(Star(simbad_oid=1, main_id="HD 1", ra_deg=0.0, dec_deg=0.0))
        session.flush()  # the write lock is held from here to the commit
        progress("holding the lock")
        holding.set()
        release.wait(timeout=10)
        session.commit()
        return "ok", "HD 1"

    first = manager.submit("fetch", "HD 1", writer)
    assert holding.wait(timeout=5)
    started = time.monotonic()
    second = manager.submit("fetch", "HD 2", lambda s, p: ("ok", None))  # needs to write its own row
    assert time.monotonic() - started < 5
    assert manager.get(first.id).progress == "holding the lock" and second.status in (
        "queued",
        "running",
        "done",
    )
    release.set()
    wait_for(lambda: manager.get(first.id).status == "done")
    manager.shutdown()
