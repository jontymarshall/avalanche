"""Choosing PostgreSQL for this machine: scripts/switch_to_postgres.py and data/database.url."""

import importlib.util
from pathlib import Path

from sqlalchemy import Boolean
from sqlalchemy.dialects import postgresql

from avalanchedb import db
from avalanchedb.models import Base

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "switch_to_postgres.py"
spec = importlib.util.spec_from_file_location("switch_to_postgres", SCRIPT)
switch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(switch)


def test_a_password_is_made_once_and_other_settings_are_kept(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ADS_API_TOKEN=abc", encoding="utf-8")
    password = switch.password_from_env_file(env_file)
    assert len(password) == 48 and switch.password_from_env_file(env_file) == password
    assert env_file.read_text(encoding="utf-8") == f"ADS_API_TOKEN=abc\nPOSTGRES_PASSWORD={password}\n"
    assert switch.local_url("a@b") == "postgresql://avalanchedb:a%40b@127.0.0.1:5432/avalanchedb"


def test_the_local_address_is_used_only_when_the_environment_names_no_database(monkeypatch) -> None:
    for name in ("DATABASE_URL", "AVALANCHEDB_DB", "DATABASE_URL_READONLY"):
        monkeypatch.delenv(name, raising=False)
    assert db.database_url() is None
    db.LOCAL_URL_FILE.write_text("postgresql://avalanchedb:x@127.0.0.1:5432/avalanchedb\n", encoding="utf-8")
    assert db.database_url().endswith("@127.0.0.1:5432/avalanchedb")
    assert db.database_url("DATABASE_URL_READONLY") is None
    monkeypatch.setenv("AVALANCHEDB_DB", "other.sqlite")
    assert db.database_url() == "sqlite:///other.sqlite"


def test_true_false_defaults_are_ones_postgresql_accepts() -> None:
    """SQLite takes `DEFAULT 0` for a boolean column; PostgreSQL refuses it."""
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, Boolean) and column.server_default is not None:
                default = column.server_default.arg.compile(dialect=postgresql.dialect())
                assert str(default) in {"false", "true"}, f"{table.name}.{column.name}"
    for migration in (Path(__file__).resolve().parents[1] / "migrations" / "versions").glob("*.py"):
        assert "sa.Boolean(), server_default=sa.text(" not in migration.read_text(encoding="utf-8")
