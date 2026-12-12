"""Schema migrations (Alembic) for a server database such as PostgreSQL.

    uv run python -m avalanchedb.migrate upgrade    bring the database to the current schema (run on every
    deploy)
    uv run python -m avalanchedb.migrate check      exit 0 if it is current, 1 if not
    uv run python -m avalanchedb.migrate stamp      mark a database whose tables already match as current

The database is DATABASE_URL (see `avalanchedb.db.database_url`). The API never changes a server database's
schema itself: at start-up `init_db` calls `require_current` and refuses to run against an old one.
SQLite files
keep the older automatic path (`init_db` creates tables and adds columns), so local use needs none of this.

To change the schema: edit `models.py`, then `uv run alembic revision --autogenerate -m "what changed"` with
DATABASE_URL pointing at a database at the previous revision, read the file it writes, and commit it. A test
fails if the models and the migrations disagree.
"""

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

from avalanchedb.db import database_url, make_engine

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def alembic_config(connection: object | None = None) -> Config:
    """Alembic's configuration; `connection` (an open SQLAlchemy connection) is what the migration runs on."""
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def head_revision() -> str:
    """The newest migration in the code."""
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def current_revision(engine: Engine) -> str | None:
    """The revision the database is at, or None for one that was never migrated."""
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def upgrade(engine: Engine) -> None:
    """Apply every migration the database lacks."""
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "head")


def stamp(engine: Engine) -> None:
    """Record the database as being at the newest revision without running anything."""
    with engine.begin() as connection:
        command.stamp(alembic_config(connection), "head")


def require_current(engine: Engine) -> None:
    """Raise RuntimeError unless the database is at the newest revision."""
    have, want = current_revision(engine), head_revision()
    if have != want:
        raise RuntimeError(
            f"the database schema is at revision {have or 'none (never migrated)'}, the code needs {want}: "
            "run `python -m avalanchedb.migrate upgrade`"
        )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in ("upgrade", "check", "stamp"):
        print("usage: python -m avalanchedb.migrate upgrade|check|stamp   (database: DATABASE_URL)")
        return 2
    url = database_url()
    if url is None:
        print("DATABASE_URL is not set")
        return 2
    engine = make_engine(url)
    if argv[0] == "upgrade":
        upgrade(engine)
        print(f"database is at revision {current_revision(engine)}")
    elif argv[0] == "stamp":
        stamp(engine)
        print(f"database marked as revision {head_revision()}")
    else:
        try:
            require_current(engine)
        except RuntimeError as error:
            print(error)
            return 1
        print(f"database is current ({head_revision()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
