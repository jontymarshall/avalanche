"""Background jobs: fetching a star takes minutes, so the API runs it on a worker thread and reports progress.

    JobManager.submit("fetch", "HD 10647", work, "ana")  returns a Job at once; `work(session, progress)`
                                                         runs on a worker; `progress("text")` reports
    JobManager.get(job_id)                               the job's state (queued, running, done or failed)

Each job gets its own database session, so jobs never share a session with a request or with each other.
A second request for the same action on the same star while one is queued or running returns that job.

Jobs are stored in the `jobs` table (who started them, when, how they ended) and kept: the table is the audit
trail, and a restart loses no history. What a running job is doing now is kept in memory only, because the
job's own session may hold the database's write lock while it runs. A job that was queued or running when
the server stopped is marked failed by `recover_interrupted`, which the one process that owns the jobs calls
at start-up.

On SQLite a running job can hold the database's one write lock for minutes (a fetch writes as it goes), and
queueing another job must not wait for it. So there the job table lives in its own file next to the database
(`jobs_session_factory`); on PostgreSQL it shares the main database.

Two ways to run them. Inline (the default): the API process runs the jobs on its own threads. External
(`external=True`, AVALANCHEDB_JOBS=external): the API only queues them, and one or more worker processes
(`avalanchedb.worker`) take them from the table with `claim_next`, so a long fit never competes with requests
and the API can restart without touching running jobs.
"""

import logging
import os
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from avalanchedb.db import add_missing_columns, make_engine, make_session_factory
from avalanchedb.models import JobRecord
from avalanchedb.names import name_key

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
INTERRUPTED = "interrupted by a restart of the server"


@dataclass
class Job:
    id: str
    action: str  # "fetch", "refresh", "fit" or "ingest"
    name: str  # the star name as requested
    status: str = "queued"  # queued, running, done or failed
    message: str = ""  # the error for a failed job, or a short result line
    progress: str = ""  # what a running job is doing now, e.g. "7 of 22 catalogs (allwise)"
    star: str | None = None  # the star's main_id once known
    submitted_by: str = "anonymous"  # the account or API token's name
    source: str | None = None  # ingest only: "catalog:<key>" or "paper:<bibcode>"
    survey: str | None = None  # ingest only: the survey the star is added to
    claimed_by: str | None = None  # the worker running it
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return asdict(self)


def jobs_session_factory(engine: Engine, main: sessionmaker[Session]) -> sessionmaker[Session]:
    """Sessions for the job table: `main` itself, except on a SQLite file, where the table gets its own file
    (`<database>.jobs.sqlite`) so that a job holding the main file's write lock never blocks the job list."""
    path = engine.url.database
    if engine.dialect.name != "sqlite" or path in (None, "", ":memory:"):
        return main
    jobs_engine = make_engine(f"sqlite:///{Path(path).with_suffix('.jobs.sqlite')}")
    JobRecord.__table__.create(jobs_engine, checkfirst=True)
    add_missing_columns(jobs_engine)  # a jobs file made by an older version
    return make_session_factory(jobs_engine)


def _iso(moment: datetime | None) -> str | None:
    """A stored time as ISO text (SQLite hands back times without their time zone: they are UTC)."""
    if moment is None:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()


def _job(record: JobRecord) -> Job:
    return Job(
        id=record.id, action=record.action, name=record.name, status=record.status, message=record.message,
        progress=record.progress or "", star=record.star, submitted_by=record.submitted_by,
        claimed_by=record.claimed_by, source=record.source, survey=record.survey,
        created_at=_iso(record.created_at) or "", started_at=_iso(record.started_at),
        finished_at=_iso(record.finished_at),
    )  # fmt: skip


# What a job does: gets its own session and a function that reports progress; returns a short result line
# and the star's main_id
ProgressFn = Callable[[str], None]
Work = Callable[[Session, ProgressFn], tuple[str, str | None]]
DEFAULT_WORKERS = 2  # jobs that run at once (AVALANCHEDB_JOB_WORKERS); the rest wait in the queue


SQLITE_WORKERS = 1  # SQLite has one writer: two jobs fetching new stars gave "database is locked"


def job_workers(default: int = DEFAULT_WORKERS) -> int:
    """AVALANCHEDB_JOB_WORKERS, else `default` (`SQLITE_WORKERS` for a SQLite database)."""
    try:
        return max(int(os.environ.get("AVALANCHEDB_JOB_WORKERS", default)), 1)
    except ValueError:
        return default


class JobManager:
    """Queues jobs, runs them (on an executor, or by `claim_next` and `run_claimed` in a worker) and keeps
    every job in the database."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        executor: Executor | None = None,
        jobs_factory: sessionmaker[Session] | None = None,
        *,
        external: bool = False,
    ) -> None:
        """`session_factory` gives each job its session; `jobs_factory` (default: same) holds the table.
        With `external` the manager only queues: a worker process runs the jobs."""
        self._session_factory = session_factory
        self._jobs_factory = jobs_factory or session_factory
        self._external = external
        # Progress goes into the table (so another process can read it), except when the table shares a SQLite
        # file with the jobs' sessions: one may hold the write lock, so there it stays in memory.
        shared_sqlite = (
            self._jobs_factory is session_factory and session_factory.kw["bind"].dialect.name == "sqlite"
        )
        self._persist_progress = not shared_sqlite
        sqlite = session_factory.kw["bind"].dialect.name == "sqlite"
        threads = job_workers(SQLITE_WORKERS if sqlite else DEFAULT_WORKERS)
        self._executor = (
            None
            if external
            else executor or ThreadPoolExecutor(max_workers=threads, thread_name_prefix="avalanchedb-job")
        )
        self._lock = threading.Lock()  # makes "is it already running?" and "queue it" one step
        self._progress: dict[str, str] = {}  # job id -> what it is doing now (running jobs only)

    def recover_interrupted(self, worker_id: str | None = None) -> int:
        """Mark the jobs a stopped process left as failed. Returns how many.

        Inline (no `worker_id`): every job still queued or running, since the one process that ran them is
        gone; call it only from that process. A worker passes its own id and loses only the jobs it was
        running; queued jobs wait for the next worker, and other workers' jobs are left alone."""
        if worker_id is None:
            wanted = JobRecord.status.in_(ACTIVE)
        else:
            wanted = (JobRecord.status == "running") & (JobRecord.claimed_by == worker_id)
        with self._jobs_factory() as session:
            stale = session.scalars(select(JobRecord).where(wanted)).all()
            for record in stale:
                record.status, record.message = "failed", INTERRUPTED
                record.finished_at = datetime.now(UTC)
            session.commit()
        return len(stale)

    def submit(
        self,
        action: str,
        name: str,
        work: Work | None,
        submitted_by: str = "anonymous",
        max_age_days: float | None = None,
        source: str | None = None,
        survey: str | None = None,
    ) -> Job:
        """Queue a job and return it, or the queued or running job for the same action, source and star.

        Inline, `work` runs on a thread now. External, `work` is not used: the worker builds its own from the
        action, name, `max_age_days`, `source` and `survey`."""
        wanted = name_key(name)
        with self._lock, self._jobs_factory() as session:
            active = session.scalars(
                select(JobRecord).where(JobRecord.status.in_(ACTIVE), JobRecord.action == action)
            ).all()
            for record in active:
                if name_key(record.name) == wanted and record.source == source:
                    return self._with_progress(_job(record))
            record = JobRecord(
                id=uuid.uuid4().hex[:12], action=action, name=name, status="queued",
                submitted_by=submitted_by, max_age_days=max_age_days, source=source, survey=survey,
            )  # fmt: skip
            session.add(record)
            session.commit()
            job_id = record.id
        if self._executor is not None and work is not None:
            self._executor.submit(self._run, job_id, work)
        return self.get(job_id)  # an inline executor has finished it already

    def claim_next(self, worker_id: str) -> Job | None:
        """Take the oldest queued job for this worker (it becomes running), or None if none is waiting.

        Several workers may call this at once: the update only succeeds for the one that finds the job still
        queued, so each job is taken once."""
        oldest_first = (JobRecord.created_at, JobRecord.id)
        with self._jobs_factory() as session:
            waiting = session.scalars(
                select(JobRecord.id).where(JobRecord.status == "queued").order_by(*oldest_first).limit(10)
            ).all()
            for job_id in waiting:
                taken = session.execute(
                    update(JobRecord)
                    .where(JobRecord.id == job_id, JobRecord.status == "queued")
                    .values(status="running", claimed_by=worker_id, started_at=datetime.now(UTC))
                )
                session.commit()
                if taken.rowcount == 1:
                    return self.get(job_id)
        return None

    def queue_state(self) -> tuple[int, float | None]:
        """(jobs waiting, seconds the oldest has waited or None). A queue that only grows: no worker."""
        with self._jobs_factory() as session:
            queued = select(JobRecord.created_at).where(JobRecord.status == "queued")
            times = session.scalars(queued.order_by(JobRecord.created_at)).all()
        if not times:
            return 0, None
        oldest = times[0] if times[0].tzinfo else times[0].replace(tzinfo=UTC)
        return len(times), (datetime.now(UTC) - oldest).total_seconds()

    def spec(self, job_id: str) -> tuple[str, str, float | None, str | None, str | None] | None:
        """(action, name, max_age_days, source, survey) of a job: what a worker needs to build its work."""
        with self._jobs_factory() as session:
            record = session.get(JobRecord, job_id)
            if record is None:
                return None
            return record.action, record.name, record.max_age_days, record.source, record.survey

    def get(self, job_id: str) -> Job | None:
        with self._jobs_factory() as session:
            record = session.get(JobRecord, job_id)
            return self._with_progress(_job(record)) if record else None

    def recent(self, limit: int = 50) -> list[Job]:
        """Newest first."""
        with self._jobs_factory() as session:
            records = session.scalars(
                select(JobRecord).order_by(JobRecord.created_at.desc(), JobRecord.id).limit(limit)
            ).all()
            return [self._with_progress(_job(r)) for r in records]

    def _with_progress(self, job: Job) -> Job:
        if job.status != "running":
            job.progress = ""
        elif job.id in self._progress:  # a job of this process: fresher than the table
            job.progress = self._progress[job.id]
        return job

    def _report(self, job_id: str, text: str) -> None:
        self._progress[job_id] = text
        if self._persist_progress:
            self._update(job_id, progress=text)

    def _update(self, job_id: str, **fields: object) -> None:
        try:
            with self._jobs_factory() as session:
                record = session.get(JobRecord, job_id)
                if record is not None:
                    for key, value in fields.items():
                        setattr(record, key, value)
                    session.commit()
        except Exception:  # noqa: BLE001 - a failed progress note must not stop the job
            logger.exception("could not update job %s", job_id)

    def _run(self, job_id: str, work: Work) -> None:
        self._update(job_id, status="running", started_at=datetime.now(UTC), claimed_by="api")
        self.run_claimed(job_id, work)

    def run_claimed(self, job_id: str, work: Work) -> None:
        """Run `work` for a job that is already running (claimed) and record how it ended. Never raises."""
        try:
            with self._session_factory() as session:
                message, star = work(session, lambda text: self._report(job_id, text))
            outcome = ("done", message, star)
        except Exception as error:  # noqa: BLE001 - a failed job is reported, never raised into the worker
            logger.exception("job %s failed", job_id)
            outcome = ("failed", f"{type(error).__name__}: {error}"[:500], None)
        status, message, star = outcome
        self._update(
            job_id, status=status, message=message, star=star, progress="", finished_at=datetime.now(UTC)
        )
        self._progress.pop(job_id, None)

    def shutdown(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
