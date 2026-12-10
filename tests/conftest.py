import pytest
from sqlalchemy.orm import Session

from stardb.db import init_db, make_engine, make_session_factory
from stardb.ingest import papers
from stardb.ingest.extract import ExtractionError


@pytest.fixture(autouse=True)
def no_paid_paper_reading(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never call the Claude API, and never read or write the project's data/papers/."""

    def refuse(pdf_path: object) -> list:
        raise ExtractionError("automatic reading is off in tests")

    monkeypatch.setattr(papers, "claude_rows", refuse)
    monkeypatch.setattr(papers, "CACHE_DIR", tmp_path_factory.mktemp("papers"))
    monkeypatch.setattr(papers, "_failures", {})


@pytest.fixture
def session() -> Session:
    """Fresh in-memory SQLite database per test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as db_session:
        yield db_session
