import pytest
from sqlalchemy.orm import Session

from avalanchedb import db
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.ingest import papers
from avalanchedb.ingest.extract import ExtractionError


@pytest.fixture(autouse=True)
def no_real_paper_reading(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never run Claude Code, and never read or write the project's data/papers/."""

    def refuse(pdf_path: object) -> list:
        raise ExtractionError("automatic reading is off in tests")

    monkeypatch.setattr(papers, "claude_rows", refuse)
    monkeypatch.setattr(papers, "CACHE_DIR", tmp_path_factory.mktemp("papers"))
    monkeypatch.setattr(papers, "_failures", {})


@pytest.fixture(autouse=True)
def never_the_local_database(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests must not connect to the database this machine has been switched to (data/database.url)."""
    monkeypatch.setattr(db, "LOCAL_URL_FILE", tmp_path_factory.mktemp("url") / "database.url")


@pytest.fixture
def session() -> Session:
    """Fresh in-memory SQLite database per test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as db_session:
        yield db_session
