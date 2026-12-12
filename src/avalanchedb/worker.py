"""The job worker: runs the fetch, refresh and fit jobs the API has queued.

    uv run python -m avalanchedb.worker          run until stopped (Ctrl+C or SIGTERM)
    uv run python -m avalanchedb.worker check    exit 0 if a worker running here touched its heartbeat file
    lately

Use it with the API in external mode (AVALANCHEDB_JOBS=external), on the same database (DATABASE_URL or
AVALANCHEDB_DB). The worker takes the oldest queued job, runs it, and takes the next; AVALANCHEDB_JOB_WORKERS
(default 2)
jobs run at once; more workers may be started on the same database. Each worker needs its own
AVALANCHEDB_WORKER_ID (default "worker"): at start-up a worker marks the jobs its previous run left "running"
as failed, and leaves queued jobs and other workers' jobs alone. On a stop signal it finishes the jobs it is
running (up to AVALANCHEDB_STOP_GRACE seconds, default 120) and takes no more.
"""

import logging
import os
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from avalanchedb.db import database_url, init_db, make_engine, make_session_factory
from avalanchedb.jobs import (
    DEFAULT_WORKERS,
    SQLITE_WORKERS,
    JobManager,
    Work,
    job_workers,
    jobs_session_factory,
)
from avalanchedb.work import make_work

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0  # how often an idle worker looks for a queued job
HEARTBEAT_SECONDS = 10.0
HEARTBEAT_MAX_AGE_SECONDS = 60.0  # `check` fails if the file is older than this
DEFAULT_STOP_GRACE_SECONDS = 120.0

WorkFor = Callable[[str, str, float | None], Work]


def heartbeat_path() -> Path:
    """The file a running worker touches: AVALANCHEDB_WORKER_HEARTBEAT, else one in the system's temporary
    folder (`/tmp` in the container; Windows has no `/tmp`)."""
    return Path(
        os.environ.get("AVALANCHEDB_WORKER_HEARTBEAT")
        or Path(tempfile.gettempdir()) / "avalanchedb-worker.heartbeat"
    )


def worker_id() -> str:
    return os.environ.get("AVALANCHEDB_WORKER_ID") or "worker"


def stop_grace() -> float:
    try:
        return max(float(os.environ.get("AVALANCHEDB_STOP_GRACE", DEFAULT_STOP_GRACE_SECONDS)), 0.0)
    except ValueError:
        return DEFAULT_STOP_GRACE_SECONDS


class Worker:
    """Takes queued jobs from `manager` and runs them on `threads` threads until `stop` is set."""

    def __init__(
        self,
        manager: JobManager,
        *,
        name: str = "worker",
        threads: int = 2,
        poll_seconds: float = POLL_SECONDS,
        work_for: WorkFor = make_work,
        heartbeat: Path | None = None,
    ) -> None:
        self.manager, self.name, self.threads = manager, name, threads
        self.poll_seconds, self.work_for, self.heartbeat = poll_seconds, work_for, heartbeat
        self.stop = threading.Event()

    def run_one(self) -> bool:
        """Take and run one queued job. Returns False when none was waiting."""
        job = self.manager.claim_next(self.name)
        if job is None:
            return False
        spec = self.manager.spec(job.id)
        logger.info(
            "%s: running %s of %r for %s (job %s)", self.name, job.action, job.name, job.submitted_by, job.id
        )
        try:
            work = self.work_for(*spec) if spec else None
        except Exception as error:  # noqa: BLE001 - an unknown action fails that job only
            work = None
            logger.exception("job %s cannot be built", job.id)
            failure = error
        if work is None:

            def work(session, progress):  # noqa: ANN001, ANN202, ARG001
                raise RuntimeError(f"cannot run this job: {failure if spec else 'it vanished'}")

        self.manager.run_claimed(job.id, work)
        return True

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                if not self.run_one():
                    self.stop.wait(self.poll_seconds)
            except Exception:  # noqa: BLE001 - e.g. the database is briefly unreachable: wait and try again
                logger.exception("could not take a job")
                self.stop.wait(self.poll_seconds * 5)

    def _beat(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat.write_text(str(time.time()))

    def run(self, grace_seconds: float = DEFAULT_STOP_GRACE_SECONDS) -> int:
        """Work until `stop` is set, then wait up to `grace_seconds` for running jobs; returns those left."""
        recovered = self.manager.recover_interrupted(self.name)
        if recovered:
            logger.warning(
                "%s: marked %d job(s) left running by its last run as failed", self.name, recovered
            )
        pool = [
            threading.Thread(target=self._loop, name=f"{self.name}-{n}", daemon=True)
            for n in range(self.threads)
        ]
        for thread in pool:
            thread.start()
        while not self.stop.wait(HEARTBEAT_SECONDS if self.heartbeat else 1.0):
            self._beat()
        deadline = time.monotonic() + grace_seconds
        for thread in pool:
            thread.join(max(deadline - time.monotonic(), 0.0))
        return sum(thread.is_alive() for thread in pool)


def check(path: Path | None = None) -> int:
    """0 if the heartbeat file was written in the last minute, else 1 (the Docker health check)."""
    path = path or heartbeat_path()
    try:
        age = time.time() - float(path.read_text())
    except (OSError, ValueError):
        print(f"no heartbeat at {path}")
        return 1
    if age > HEARTBEAT_MAX_AGE_SECONDS:
        print(f"last heartbeat {age:.0f} s ago")
        return 1
    print("worker is running")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["check"]:
        return check()
    if argv:
        print("usage: python -m avalanchedb.worker [check]")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("alembic").setLevel(logging.WARNING)  # its schema check is chatty at INFO
    engine = make_engine(database_url())
    init_db(engine)
    factory = make_session_factory(engine)
    manager = JobManager(factory, jobs_factory=jobs_session_factory(engine, factory), external=True)
    threads = job_workers(SQLITE_WORKERS if engine.dialect.name == "sqlite" else DEFAULT_WORKERS)
    worker = Worker(manager, name=worker_id(), threads=threads, heartbeat=heartbeat_path())
    worker._beat()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: worker.stop.set())
    logger.info("%s: waiting for jobs (%d at a time)", worker.name, worker.threads)
    unfinished = worker.run(stop_grace())
    if unfinished:
        logger.warning(
            "%s: stopped with %d job thread(s) still running; they will be marked failed",
            worker.name,
            unfinished,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
