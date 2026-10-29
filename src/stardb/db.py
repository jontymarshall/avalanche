"""Database engine, sessions and read helpers."""

from pathlib import Path

import pandas as pd
from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from stardb.models import Alias, Base, Measurement, Star, normalize_name

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "stardb.sqlite"


def make_engine(url: str | None = None) -> Engine:
    """Create an engine. Defaults to the local SQLite file in `data/`."""
    if url is None:
        DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{DEFAULT_DB_PATH}"
    engine = create_engine(url)

    if engine.dialect.name == "sqlite":
        # SQLite ignores foreign keys (and ON DELETE CASCADE) unless switched on per connection.
        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _record) -> None:  # noqa: ANN001
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

    return engine


def init_db(engine: Engine) -> None:
    """Create all tables that do not exist yet."""
    Base.metadata.create_all(engine)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def find_star_by_name(session: Session, name: str) -> Star | None:
    """Look up a star by any stored alias (case/whitespace insensitive)."""
    query = select(Star).join(Alias).where(Alias.name_normalized == normalize_name(name))
    return session.scalars(query).first()


def wide_measurements_table(session: Session) -> pd.DataFrame:
    """Pivot `measurements` into one row per star and one column per parameter.

    When several catalogs provide the same parameter, the most recently fetched value wins.
    Used by the group view for filtering on any field.
    """
    long = pd.DataFrame(
        session.execute(
            select(Measurement.star_id, Measurement.parameter, Measurement.value).order_by(
                Measurement.fetched_at
            )
        ).all(),
        columns=["star_id", "parameter", "value"],
    )
    stars = pd.DataFrame(
        session.execute(select(Star.id, Star.main_id, Star.ra_deg, Star.dec_deg)).all(),
        columns=["star_id", "main_id", "ra_deg", "dec_deg"],
    )
    if long.empty:
        return stars.set_index("star_id")

    wide = long.pivot_table(index="star_id", columns="parameter", values="value", aggfunc="last")
    wide.columns.name = None
    return stars.set_index("star_id").join(wide)
