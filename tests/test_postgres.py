"""Runs the database code against a real PostgreSQL. Skipped unless AVALANCHEDB_TEST_POSTGRES_URL names a
SCRATCH database: each test empties its `public` schema first. For example, with Docker:

    docker run --rm -d -p 5433:5432 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=avalanchedb_test \\
        postgres:17-alpine
    export AVALANCHEDB_TEST_POSTGRES_URL=postgresql://postgres:test@127.0.0.1:5433/avalanchedb_test
    uv run pytest tests/test_postgres.py
"""

import os
import sys
import threading
import time
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

from avalanchedb import migrate
from avalanchedb.db import Base, init_db, make_engine, make_session_factory, normalize_url
from avalanchedb.jobs import JobManager
from avalanchedb.models import Alias, JobRecord, Star

URL = os.environ.get("AVALANCHEDB_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="set AVALANCHEDB_TEST_POSTGRES_URL to a scratch PostgreSQL database"
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


@pytest.fixture
def engine():  # noqa: ANN201
    engine = make_engine(normalize_url(URL))
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    yield engine
    engine.dispose()


def test_init_db_refuses_an_unmigrated_database_and_accepts_a_migrated_one(engine) -> None:  # noqa: ANN001
    with pytest.raises(RuntimeError, match="avalanchedb.migrate upgrade"):
        init_db(engine)
    migrate.upgrade(engine)
    init_db(engine)
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_stars_jobs_and_the_constraints_work(engine) -> None:  # noqa: ANN001
    migrate.upgrade(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        star = Star(simbad_oid=1, main_id="HD 1", ra_deg=1.0, dec_deg=2.0)
        star.aliases = [Alias("HD 1")]
        session.add(star)
        session.commit()
    manager = JobManager(factory)
    job = manager.submit("fetch", "HD 1", lambda session, progress: ("ok", "HD 1"), "ana")
    for _ in range(100):
        if manager.get(job.id).status == "done":
            break
        time.sleep(0.05)
    assert manager.get(job.id).submitted_by == "ana" and manager.recover_interrupted() == 0
    with factory() as session:
        assert session.get(JobRecord, job.id).status == "done"


def test_the_sqlite_copy_script(engine, tmp_path) -> None:  # noqa: ANN001
    import sqlite_to_postgres

    migrate.upgrade(engine)
    source = make_engine(f"sqlite:///{tmp_path / 'old.sqlite'}")
    init_db(source)
    with make_session_factory(source)() as session:
        star = Star(simbad_oid=7, main_id="HD 7", ra_deg=1.0, dec_deg=2.0)
        star.aliases = [Alias("HD 7"), Alias("HIP 7")]
        session.add(star)
        session.commit()
    os.environ["DATABASE_URL"] = URL
    try:
        assert sqlite_to_postgres.main([str(tmp_path / "old.sqlite")]) == 0
        assert sqlite_to_postgres.main([str(tmp_path / "old.sqlite")]) == 1  # not into a database with rows
    finally:
        del os.environ["DATABASE_URL"]
    with make_session_factory(engine)() as session:
        new = Star(simbad_oid=8, main_id="HD 8", ra_deg=0.0, dec_deg=0.0)
        session.add(new)
        session.commit()  # the id counter was moved past the copied row
        assert new.id > 1


def test_two_workers_never_take_the_same_job(engine) -> None:  # noqa: ANN001
    migrate.upgrade(engine)
    factory = make_session_factory(engine)
    queue = JobManager(factory, external=True)
    ids = [queue.submit("fetch", f"HD {n}", None).id for n in range(20)]
    taken: list[str] = []

    def take(worker: str) -> None:
        mine = JobManager(factory, external=True)
        while job := mine.claim_next(worker):
            taken.append(job.id)

    threads = [threading.Thread(target=take, args=(f"w{n}",)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(taken) == sorted(ids)
