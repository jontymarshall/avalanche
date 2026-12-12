import threading
import time

import pytest
from fastapi.testclient import TestClient
from test_api import nothing_found, resolver
from test_jobs import wait_for
from test_sed import GRID

from avalanchedb.api import create_app
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import INTERRUPTED, JobManager, jobs_session_factory
from avalanchedb.models import JobRecord
from avalanchedb.work import make_work
from avalanchedb.worker import Worker, check, heartbeat_path


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'worker.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


def ok(session, progress):  # noqa: ANN001, ANN202
    return "ok", None


def test_an_external_manager_only_queues(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    job = manager.submit("refresh", "HD 1", ok, "ana", 7.0)
    assert (job.status, job.submitted_by, job.claimed_by) == ("queued", "ana", None)
    assert manager.spec(job.id) == ("refresh", "HD 1", 7.0, None, None)
    assert manager.queue_state()[0] == 1
    assert manager.submit("refresh", "hd 1", ok).id == job.id  # a repeat is the same job
    assert manager.spec("missing") is None


def test_a_worker_takes_the_oldest_job_once(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    ids = [manager.submit("fetch", f"HD {n}", ok).id for n in range(6)]
    taken: list[str] = []
    lock = threading.Lock()

    def take(worker: str) -> None:
        mine = JobManager(factory, external=True)  # each worker has its own manager, as in separate processes
        while job := mine.claim_next(worker):
            with lock:
                taken.append(job.id)

    threads = [threading.Thread(target=take, args=(f"w{n}",)) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert sorted(taken) == sorted(ids)  # every job exactly once, by some worker
    assert manager.claim_next("w9") is None
    assert {manager.get(i).status for i in ids} == {"running"}
    assert {manager.get(i).claimed_by for i in ids} <= {"w0", "w1", "w2"}


def test_the_oldest_job_goes_first(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    first = manager.submit("fetch", "HD 1", ok)
    time.sleep(0.01)
    manager.submit("fetch", "HD 2", ok)
    assert manager.claim_next("w").id == first.id


def test_run_one_runs_the_job_the_api_queued(factory) -> None:  # noqa: ANN001
    app = create_app(
        factory, resolver=resolver, query=nothing_found, grid=GRID, jobs=JobManager(factory, external=True)
    )
    client = TestClient(app)
    queued = client.post("/jobs", json={"action": "fetch", "name": "HD 7"}).json()
    health = client.get("/health").json()
    assert (
        queued["status"] == "queued" and health["queued_jobs"] == 1 and health["oldest_queued_seconds"] >= 0
    )

    worker = Worker(
        JobManager(factory, external=True),
        name="w1",
        work_for=lambda action, name, age, *_: make_work(
            action, name, age, resolver=resolver, query=nothing_found, grid=GRID
        ),
    )
    assert worker.run_one() is True and worker.run_one() is False
    done = client.get(f"/jobs/{queued['id']}").json()
    assert (done["status"], done["star"], done["claimed_by"], done["progress"]) == ("done", "HD 7", "w1", "")
    assert client.get("/stars", params={"q": "HD 7"}).json()["total"] == 1
    assert client.get("/health").json()["queued_jobs"] == 0


def test_a_job_that_cannot_be_built_fails_alone(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    bad = manager.submit("explode", "HD 1", None)
    good = manager.submit("fetch", "HD 2", None)

    def work_for(action: str, name: str, age: float | None, *_: object):  # noqa: ANN202
        return ok if action == "fetch" else {}[action]  # an unknown action raises KeyError

    worker = Worker(manager, name="w", work_for=work_for)
    while worker.run_one():
        pass
    assert manager.get(bad.id).status == "failed" and "cannot run this job" in manager.get(bad.id).message
    assert manager.get(good.id).status == "done"


def test_progress_is_visible_to_another_process(factory) -> None:  # noqa: ANN001
    jobs_factory = jobs_session_factory(
        factory.kw["bind"], factory
    )  # the job table in its own file, as in use

    def manager() -> JobManager:
        return JobManager(factory, jobs_factory=jobs_factory, external=True)

    queue = manager()
    reached, release = threading.Event(), threading.Event()

    def slow(session, progress):  # noqa: ANN001, ANN202
        progress("3 of 22 catalogs (allwise)")
        reached.set()
        release.wait(timeout=10)
        return "ok", "HD 1"

    job = queue.submit("fetch", "HD 1", None)
    worker = Worker(manager(), name="w", work_for=lambda *_: slow)
    runner = threading.Thread(target=worker.run_one)
    runner.start()
    assert reached.wait(timeout=10)
    seen = manager().get(job.id)  # a different manager: only the table is shared
    assert seen.status == "running" and seen.progress == "3 of 22 catalogs (allwise)"
    release.set()
    runner.join(timeout=10)
    assert queue.get(job.id).progress == "" and queue.get(job.id).status == "done"


def test_a_restarted_worker_fails_only_its_own_running_jobs(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    mine, theirs, waiting = (manager.submit("fetch", f"HD {n}", None) for n in (1, 2, 3))
    with factory() as session:
        for job, worker in ((mine, "w1"), (theirs, "w2")):
            record = session.get(JobRecord, job.id)
            record.status, record.claimed_by = "running", worker
        session.commit()
    assert JobManager(factory, external=True).recover_interrupted("w1") == 1
    assert manager.get(mine.id).status == "failed" and manager.get(mine.id).message == INTERRUPTED
    assert manager.get(theirs.id).status == "running" and manager.get(waiting.id).status == "queued"


def test_workers_run_jobs_until_told_to_stop(factory) -> None:  # noqa: ANN001
    manager = JobManager(factory, external=True)
    ids = [manager.submit("fetch", f"HD {n}", None).id for n in range(5)]
    worker = Worker(
        JobManager(factory, external=True), name="w", threads=2, poll_seconds=0.01, work_for=lambda *_: ok
    )
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(worker.run(grace_seconds=10)))
    thread.start()
    wait_for(lambda: all(manager.get(i).status == "done" for i in ids))
    worker.stop.set()
    thread.join(timeout=10)
    assert result == [0] and not thread.is_alive()


def test_the_heartbeat_check(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "beat"
    assert check(path) == 1  # none yet
    path.write_text(str(time.time()))
    assert check(path) == 0
    path.write_text(str(time.time() - 300))
    assert check(path) == 1
    path.write_text("garbage")
    assert check(path) == 1


def test_the_default_heartbeat_file_is_in_a_folder_that_exists(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("AVALANCHEDB_WORKER_HEARTBEAT", raising=False)
    assert heartbeat_path().parent.is_dir()  # Windows has no /tmp
