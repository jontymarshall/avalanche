"""Background jobs: fetching a star takes minutes, so the API runs it on a worker thread and reports progress.

    JobManager.submit("fetch", "HD 10647", work)    returns a Job at once; `work(session, progress)` runs on
                                                    a worker, and `progress("text")` tells what it is doing
    JobManager.get(job_id)                          the job's current state (queued, running, done, failed)

Each job gets its own database session, so jobs never share a session with a request or with each other.
A second request for the same action on the same star while one is queued or running returns that job.
"""

import logging
import os
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from stardb.models import normalize_name

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
MAX_KEPT_JOBS = 200


@dataclass
class Job:
    id: str
    action: str  # "fetch", "refresh" or "fit"
    name: str  # the star name as requested
    status: str = "queued"  # queued, running, done or failed
    message: str = ""  # the error for a failed job, or a short result line
    progress: str = ""  # what a running job is doing now, e.g. "7 of 22 catalogs (allwise)"
    star: str | None = None  # the star's main_id once known
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return asdict(self)


# What a job does: gets its own session and a function that reports progress; returns a short result line
# and the star's main_id
ProgressFn = Callable[[str], None]
Work = Callable[[Session, ProgressFn], tuple[str, str | None]]
DEFAULT_WORKERS = 2  # jobs that run at once (STARDB_JOB_WORKERS); the rest wait in the queue


def job_workers() -> int:
    try:
        return max(int(os.environ.get("STARDB_JOB_WORKERS", DEFAULT_WORKERS)), 1)
    except ValueError:
        return DEFAULT_WORKERS


class JobManager:
    """Runs jobs on an executor and remembers the most recent ones."""

    def __init__(self, session_factory: sessionmaker[Session], executor: Executor | None = None) -> None:
        self._session_factory = session_factory
        self._executor = executor or ThreadPoolExecutor(
            max_workers=job_workers(), thread_name_prefix="stardb-job"
        )
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def submit(self, action: str, name: str, work: Work) -> Job:
        """Queue `work` and return its Job, or the running job for the same action and star."""
        key = (action, normalize_name(name))
        with self._lock:
            for job in self._jobs.values():
                if job.status in ACTIVE and (job.action, normalize_name(job.name)) == key:
                    return job
            job = Job(id=uuid.uuid4().hex[:12], action=action, name=name)
            self._jobs[job.id] = job
            self._forget_old_jobs()
        self._executor.submit(self._run, job, work)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 50) -> list[Job]:
        """Newest first."""
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)[:limit]

    def _set_progress(self, job: Job, text: str) -> None:
        with self._lock:
            job.progress = text

    def _forget_old_jobs(self) -> None:
        finished = [j for j in self._jobs.values() if j.status not in ACTIVE]
        for job in sorted(finished, key=lambda j: j.created_at)[: max(len(self._jobs) - MAX_KEPT_JOBS, 0)]:
            del self._jobs[job.id]

    def _run(self, job: Job, work: Work) -> None:
        with self._lock:
            job.status = "running"
        try:
            with self._session_factory() as session:
                message, star = work(session, lambda text: self._set_progress(job, text))
            outcome = ("done", message, star)
        except Exception as error:  # noqa: BLE001 - a failed job is reported, never raised into the worker
            logger.exception("job %s (%s %s) failed", job.id, job.action, job.name)
            outcome = ("failed", f"{type(error).__name__}: {error}"[:500], None)
        with self._lock:
            job.status, job.message, job.star = outcome
            job.progress = ""
            job.finished_at = datetime.now(UTC).isoformat()

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
