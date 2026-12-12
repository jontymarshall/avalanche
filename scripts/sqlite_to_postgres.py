"""Copy a avalanchedb SQLite database into an empty, migrated PostgreSQL database.

    export DATABASE_URL=postgresql://user:password@host/avalanchedb
    uv run python -m avalanchedb.migrate upgrade
    uv run python scripts/sqlite_to_postgres.py data/avalanchedb.sqlite

Tables are copied in dependency order in batches, the id counters are moved past the copied ids, and the row
counts of every table are compared at the end (exit code 1 if any differ). The target must have no
rows. The job
history in `<database>.jobs.sqlite`, if it exists, is copied too.
"""

import sys
from pathlib import Path

from sqlalchemy import Engine, func, insert, select, text

from avalanchedb.db import database_url, make_engine
from avalanchedb.migrate import require_current
from avalanchedb.models import Base, JobRecord

BATCH = 5000


def count(engine: Engine, table) -> int:  # noqa: ANN001
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(table))


def copy_table(source: Engine, target: Engine, table) -> int:  # noqa: ANN001
    """Copy every row of `table`; returns how many."""
    copied = 0
    with source.connect() as read, target.begin() as write:
        rows = read.execute(select(table)).mappings()
        while batch := rows.fetchmany(BATCH):
            write.execute(insert(table), [dict(row) for row in batch])
            copied += len(batch)
    return copied


def reset_counters(target: Engine) -> None:
    """Move each integer id sequence past the highest copied id, so new rows do not collide."""
    with target.begin() as connection:
        for table in Base.metadata.sorted_tables:
            key = list(table.primary_key.columns)
            if len(key) == 1 and key[0].type.python_type is int:
                connection.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{table.name}', '{key[0].name}'), "
                        f"COALESCE((SELECT MAX({key[0].name}) FROM {table.name}), 1))"
                    )
                )


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not Path(argv[0]).exists():
        print("usage: sqlite_to_postgres.py <avalanchedb.sqlite>   (target: DATABASE_URL)")
        return 2
    url = database_url()
    if url is None or url.startswith("sqlite"):
        print("set DATABASE_URL to the PostgreSQL database")
        return 2
    source = make_engine(f"sqlite:///{argv[0]}")
    target = make_engine(url)
    require_current(target)
    for table in Base.metadata.sorted_tables:
        if table.name != "jobs" and count(target, table):
            print(f"{table.name} already has rows: the target must be empty")
            return 1

    jobs_file = Path(argv[0]).with_suffix(".jobs.sqlite")
    sources = {t.name: source for t in Base.metadata.sorted_tables if t.name != "jobs"}
    jobs_source = make_engine(f"sqlite:///{jobs_file}") if jobs_file.exists() else None
    failed = False
    for table in Base.metadata.sorted_tables:
        engine = jobs_source if table is JobRecord.__table__ else sources.get(table.name)
        if engine is None:
            continue
        copied = copy_table(engine, target, table)
        there = count(target, table)
        flag = "" if copied == count(engine, table) == there else "   <-- DIFFERS"
        failed = failed or bool(flag)
        print(f"{table.name:18s} {copied:8d} rows{flag}")
    reset_counters(target)
    print("row counts differ: do not use this copy" if failed else "copied; counts match")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
