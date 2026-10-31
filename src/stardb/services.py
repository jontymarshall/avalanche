"""Service layer: the operations the API and dashboard call.

    get_or_fetch_star   look a star up by any name; on a miss resolve it in SIMBAD and fetch every catalog
    refresh_star        query the catalogs again for a stored star (the manual "refresh" button)
    adopt_astrometry    fill the star's adopted parallax, distance and proper motions from its measurements

Network access is injected (`resolver`, `query`), so everything here runs offline in tests.
"""

import logging
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from stardb.catalogs import Catalog, load_catalogs
from stardb.db import find_star_by_name
from stardb.ingest.pipeline import store_star
from stardb.ingest.simbad import SimbadStar, resolve_name
from stardb.ingest.stored_sources import apply_stored_sources
from stardb.ingest.vizier import QueryFunction, fetch_all_catalogs
from stardb.models import Alias, Measurement, Star

logger = logging.getLogger(__name__)

Resolver = Callable[[str], SimbadStar]

# Catalogs tried in order for the adopted parallax; proper motions come from Gaia only.
PARALLAX_CATALOGS = ["gaia_dr3", "hipparcos"]
PROPER_MOTION_CATALOG = "gaia_dr3"


def default_catalogs() -> list[Catalog]:
    """Catalogs fetched by default: configured and verified against the live service."""
    return [catalog for catalog in load_catalogs() if catalog.columns and catalog.verified]


def _latest(session: Session, star: Star, catalog: str, parameter: str) -> Measurement | None:
    return session.scalars(
        select(Measurement)
        .where(
            Measurement.star_id == star.id, Measurement.catalog == catalog, Measurement.parameter == parameter
        )
        .order_by(Measurement.fetched_at.desc())
    ).first()


def adopt_astrometry(session: Session, star: Star) -> None:
    """Set the star's adopted parallax, implied distance and Gaia proper motions from its measurements.

    Parallax is Gaia DR3's, else Hipparcos'. The distance is 1000 / parallax; its asymmetric errors come from
    the parallax interval [p - e, p + e], and the upper one is left empty when that interval reaches zero.
    A parallax that is not positive gives no distance. Fields with no source are cleared. Caller commits.
    """
    star.parallax_mas = star.parallax_err_lo_mas = star.parallax_err_hi_mas = star.parallax_source = None
    star.distance_pc = star.distance_err_lo_pc = star.distance_err_hi_pc = None
    for catalog in PARALLAX_CATALOGS:
        parallax = _latest(session, star, catalog, "parallax")
        if parallax is not None and parallax.value is not None:
            star.parallax_mas = parallax.value
            star.parallax_err_lo_mas = star.parallax_err_hi_mas = parallax.error
            star.parallax_source = catalog
            break

    if star.parallax_mas is not None and star.parallax_mas > 0:
        value, error = star.parallax_mas, star.parallax_err_hi_mas
        star.distance_pc = 1000.0 / value
        if error is not None:
            star.distance_err_lo_pc = star.distance_pc - 1000.0 / (value + error)
            if value > error:
                star.distance_err_hi_pc = 1000.0 / (value - error) - star.distance_pc

    for parameter, attribute in [("pm_ra", "pm_ra"), ("pm_dec", "pm_dec")]:
        measurement = _latest(session, star, PROPER_MOTION_CATALOG, parameter)
        value = None if measurement is None else measurement.value
        error = None if measurement is None else measurement.error
        setattr(star, f"{attribute}_masyr", value)
        setattr(star, f"{attribute}_err_lo_masyr", error)
        setattr(star, f"{attribute}_err_hi_masyr", error)


def _fetch_and_adopt(
    session: Session,
    star: Star,
    catalogs: list[Catalog] | None,
    query: QueryFunction | None,
    fetch_options: dict[str, float],
) -> None:
    chosen = default_catalogs() if catalogs is None else catalogs
    # Gaia first: its proper motion lets the other searches follow a fast-moving star to each catalog's epoch.
    first = [c for c in chosen if c.key == PROPER_MOTION_CATALOG]
    rest = [c for c in chosen if c.key != PROPER_MOTION_CATALOG]
    fetch_all_catalogs(session, star, first, query=query, **fetch_options)
    session.flush()
    adopt_astrometry(session, star)
    fetch_all_catalogs(session, star, rest, query=query, **fetch_options)
    session.flush()
    adopt_astrometry(session, star)
    # curated paper values go in the same database, so the SED fit reads everything from one place
    apply_stored_sources(session, star)
    session.flush()


def get_or_fetch_star(
    session: Session,
    name: str,
    *,
    resolver: Resolver = resolve_name,
    query: QueryFunction | None = None,
    catalogs: list[Catalog] | None = None,
    **fetch_options: float,
) -> Star:
    """Return the star called `name`, fetching it first if it is not stored.

    A name already known as an alias is answered from the database with no network. Otherwise SIMBAD resolves
    the name; if that object is already stored under other names the new name is added as an alias and nothing
    is refetched. A new star gets every catalog fetched (failures are recorded per catalog, not raised) and
    the curated paper values applied (`apply_stored_sources`).
    `fetch_options` (attempts, backoff_seconds) go to the catalog fetches.
    Raises StarNotFoundError if SIMBAD does not know the name, SimbadError if SIMBAD cannot be reached.
    """
    star = find_star_by_name(session, name)
    if star is not None:
        return star

    simbad_star = resolver(name)
    existing = session.scalars(select(Star).where(Star.simbad_oid == simbad_star.oid)).first()
    star = store_star(session, simbad_star, queried_name=name)
    session.flush()
    if existing is None:
        _fetch_and_adopt(session, star, catalogs, query, fetch_options)
    session.commit()
    return star


def refresh_star(
    session: Session,
    name: str,
    *,
    query: QueryFunction | None = None,
    catalogs: list[Catalog] | None = None,
    **fetch_options: float,
) -> Star:
    """Query every catalog again for a stored star and recompute its adopted values.

    Each catalog's earlier fetch (and the rows it produced) is replaced, including after an earlier error.
    Raises LookupError if the star is not stored; use `get_or_fetch_star` first.
    """
    star = find_star_by_name(session, name)
    if star is None:
        raise LookupError(f"star {name!r} is not in the database")
    _fetch_and_adopt(session, star, catalogs, query, fetch_options)
    session.commit()
    return star


def known_names(session: Session, star: Star) -> list[str]:
    """Every stored name of a star, for display."""
    return list(session.scalars(select(Alias.name).where(Alias.star_id == star.id).order_by(Alias.name)))


__all__ = [
    "adopt_astrometry",
    "default_catalogs",
    "get_or_fetch_star",
    "known_names",
    "refresh_star",
]
