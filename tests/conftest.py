import pytest
from sqlalchemy.orm import Session

from stardb.db import init_db, make_engine, make_session_factory


@pytest.fixture
def session() -> Session:
    """Fresh in-memory SQLite database per test."""
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    with make_session_factory(engine)() as db_session:
        yield db_session
