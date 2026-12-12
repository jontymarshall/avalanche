import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect

from avalanchedb import migrate
from avalanchedb.api import create_default_app
from avalanchedb.db import Base, database_url, make_engine, normalize_url, pool_size


@pytest.fixture
def engine(tmp_path):  # noqa: ANN001, ANN201
    return make_engine(f"sqlite:///{tmp_path / 'migrated.sqlite'}")


def test_the_migrations_build_exactly_the_schema_of_the_models(engine) -> None:  # noqa: ANN001
    migrate.upgrade(engine)
    assert set(inspect(engine).get_table_names()) == {*Base.metadata.tables, "alembic_version"}
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []  # edit models.py -> add a migration
    assert migrate.current_revision(engine) == migrate.head_revision()


def test_an_unmigrated_database_is_refused_until_it_is_upgraded(engine) -> None:  # noqa: ANN001
    with pytest.raises(RuntimeError, match=r"never migrated.*avalanchedb.migrate upgrade"):
        migrate.require_current(engine)
    migrate.upgrade(engine)
    migrate.require_current(engine)
    migrate.upgrade(engine)  # running it again changes nothing


def test_stamp_marks_a_database_as_current_without_changing_it(engine) -> None:  # noqa: ANN001
    Base.metadata.create_all(engine)
    migrate.stamp(engine)
    migrate.require_current(engine)


def test_the_command_line(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert migrate.main(["upgrade"]) == 2 and migrate.main([]) == 2  # no database named
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli.sqlite'}")
    assert migrate.main(["check"]) == 1
    assert migrate.main(["upgrade"]) == 0 and migrate.main(["check"]) == 0
    assert migrate.head_revision() in capsys.readouterr().out


def test_database_urls(monkeypatch) -> None:  # noqa: ANN001
    for name in ("DATABASE_URL", "DATABASE_URL_READONLY", "AVALANCHEDB_DB"):
        monkeypatch.delenv(name, raising=False)
    assert database_url() is None
    monkeypatch.setenv("AVALANCHEDB_DB", "a.sqlite")
    assert database_url() == "sqlite:///a.sqlite" and database_url("DATABASE_URL_READONLY") is None
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db/avalanchedb")  # the form hosting services give
    assert database_url() == "postgresql+psycopg://u:p@db/avalanchedb"  # and it wins over AVALANCHEDB_DB
    assert normalize_url("postgresql://u@h/d") == "postgresql+psycopg://u@h/d"
    assert normalize_url("postgresql+psycopg://u@h/d") == normalize_url("postgresql+psycopg://u@h/d")
    assert normalize_url("sqlite:///x.sqlite") == "sqlite:///x.sqlite"


def test_a_server_engine_is_pooled_and_checks_its_connections(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("AVALANCHEDB_DB_POOL", "7")
    engine = make_engine("postgresql://u:p@localhost:1/none")  # nothing connects until it is used
    assert engine.dialect.name == "postgresql" and engine.pool.size() == 7 and engine.pool._pre_ping
    monkeypatch.setenv("AVALANCHEDB_DB_POOL", "many")
    assert pool_size() == 10


def test_the_default_app_follows_database_url(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("DATABASE_URL_READONLY", raising=False)
    monkeypatch.setenv("AVALANCHEDB_DB", str(tmp_path / "ignored.sqlite"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'chosen.sqlite'}")
    create_default_app()
    assert (tmp_path / "chosen.sqlite").exists() and not (tmp_path / "ignored.sqlite").exists()
