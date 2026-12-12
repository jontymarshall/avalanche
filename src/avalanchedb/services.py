"""Service layer: the operations the API and dashboard call.

    get_or_fetch_star   look a star up by any name; on a miss resolve it in SIMBAD and fetch every catalog
    refresh_star        query the catalogs again for a stored star (the manual "refresh" button)
    adopt_astrometry    fill the star's adopted parallax, distance and proper motions from its measurements
    query_stars         filter, sort and page the group table (any star, measurement or disk column)
    star_points         the same filters, all matches, one list per column (for plots)
    table_schema        the group table's columns with their kind, for building controls
    star_detail         everything stored for one star as plain JSON-ready data

Network access is injected (`resolver`, `query`), so everything here runs offline in tests.
"""

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pandas as pd
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from avalanchedb.catalogs import Catalog, load_catalogs
from avalanchedb.db import STAR_FIELDS, find_star_by_name, wide_table
from avalanchedb.ingest.pipeline import store_star
from avalanchedb.ingest.simbad import SimbadStar, resolve_name
from avalanchedb.ingest.stored_sources import apply_stored_sources
from avalanchedb.ingest.vizier import QueryFunction, fetch_all_catalogs
from avalanchedb.models import Alias, CatalogFetch, Measurement, SedFit, Star, StellarFit, normalize_name
from avalanchedb.surveys import find_survey, survey_star_ids

logger = logging.getLogger(__name__)

Resolver = Callable[[str], SimbadStar]

# Catalogs tried in order for the adopted parallax; proper motions come from Gaia only.
PARALLAX_CATALOGS = ["gaia_dr3", "hipparcos", "gaia_dr2"]  # in order of preference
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

    Parallax is Gaia DR3's, else Hipparcos', else Gaia DR2's.
    The distance is 1000 / parallax; its asymmetric errors come from the parallax interval [p - e, p + e],
    and the upper one is left empty when that interval reaches zero. A parallax that is not positive gives
    no distance. Fields with no source are cleared. Caller commits.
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


# a catalog fetched within this many days is not queried again by a cached refresh (AVALANCHEDB_CACHE_DAYS)
DEFAULT_CACHE_DAYS = 30.0
FRESH_STATUSES = ("matched", "no_match")  # an error is never fresh: it is always tried again


def cache_days() -> float:
    """The cache lifetime in days: AVALANCHEDB_CACHE_DAYS, default 30."""
    try:
        return float(os.environ.get("AVALANCHEDB_CACHE_DAYS", DEFAULT_CACHE_DAYS))
    except ValueError:
        return DEFAULT_CACHE_DAYS


def fresh_catalog_keys(
    session: Session, star: Star, catalogs: list[Catalog], max_age_days: float, now: datetime | None = None
) -> set[str]:
    """Keys of `catalogs` that were fetched for `star` within `max_age_days` and did not fail."""
    now = now or datetime.now(UTC)
    wanted = {c.key for c in catalogs}
    fresh = set()
    for fetch in session.scalars(select(CatalogFetch).where(CatalogFetch.star_id == star.id)):
        taken = fetch.fetched_at if fetch.fetched_at.tzinfo else fetch.fetched_at.replace(tzinfo=UTC)
        recent = now - taken <= timedelta(days=max_age_days)
        if fetch.catalog in wanted and fetch.status in FRESH_STATUSES and recent:
            fresh.add(fetch.catalog)
    return fresh


def fetch_summary(star: Star) -> str:
    """ "22 catalogs: 17 matched, 4 no match, 1 error", counting only the configured catalogs."""
    known = {c.key for c in load_catalogs()}
    counts: dict[str, int] = {}
    for fetch in star.fetches:
        if fetch.catalog in known:
            counts[fetch.status] = counts.get(fetch.status, 0) + 1
    total = sum(counts.values())
    parts = [f"{counts[s]} {s.replace('_', ' ')}" for s in ("matched", "no_match", "error") if s in counts]
    return f"{total} catalogs: {', '.join(parts)}" if parts else "no catalogs fetched"


def _fetch_and_adopt(
    session: Session,
    star: Star,
    catalogs: list[Catalog] | None,
    query: QueryFunction | None,
    fetch_options: dict[str, float],
    *,
    max_age_days: float | None = None,
    progress: Callable[[str], None] | None = None,
) -> None:
    chosen = default_catalogs() if catalogs is None else catalogs
    fresh = fresh_catalog_keys(session, star, chosen, max_age_days) if max_age_days is not None else set()
    todo = [c for c in chosen if c.key not in fresh]
    # Gaia first: its proper motion lets the other searches follow a fast-moving star to each catalog's epoch.
    first = [c for c in todo if c.key == PROPER_MOTION_CATALOG]
    rest = [c for c in todo if c.key != PROPER_MOTION_CATALOG]
    total = len([c for c in chosen if c.columns])
    already = len([c for c in chosen if c.columns and c.key in fresh])

    def report(offset: int) -> Callable[[int, int, str], None] | None:
        if progress is None:
            return None
        cached = f", {already} from the cache" if already else ""
        return lambda done, _total, key: progress(
            f"{already + offset + done} of {total} catalogs ({key}){cached}"
        )

    fetch_all_catalogs(session, star, first, query=query, progress=report(0), **fetch_options)
    session.flush()
    adopt_astrometry(session, star)
    fetch_all_catalogs(session, star, rest, query=query, progress=report(len(first)), **fetch_options)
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
    progress: Callable[[str], None] | None = None,
    fit: Callable[[Session, Star], object] | None = None,
    **fetch_options: float,
) -> Star:
    """Return the star called `name`, fetching it first if it is not stored.

    A name already known as an alias is answered from the database with no network. Otherwise SIMBAD resolves
    the name; if that object is already stored under other names the new name is added as an alias and nothing
    is refetched. A new star gets every catalog fetched (failures are recorded per catalog, not raised) and
    the curated paper values applied (`apply_stored_sources`). The catalogs are queried at the same time,
    within each service's rate limit. `progress` gets a line of text as each catalog finishes.
    `fit(session, star)` (normally `fit_star_sed`) runs once on a star that is new to the database, after its
    catalogs are stored; the star stays stored if the fit fails (the failure is logged and the fit can be
    repeated by a "fit" job).
    `fetch_options` (attempts, backoff_seconds) go to the catalog fetches.
    Raises StarNotFoundError if SIMBAD does not know the name, SimbadError if SIMBAD cannot be reached.
    """
    star = find_star_by_name(session, name)
    if star is not None:
        return star

    if progress is not None:
        progress("resolving the name in SIMBAD")
    simbad_star = resolver(name)
    existing = session.scalars(select(Star).where(Star.simbad_oid == simbad_star.oid)).first()
    star = store_star(session, simbad_star, queried_name=name)
    session.flush()
    if existing is None:
        _fetch_and_adopt(session, star, catalogs, query, fetch_options, progress=progress)
        session.commit()  # the fetched data is safe whatever the fit does
        if fit is not None:
            if progress is not None:
                progress("fitting the photosphere and the disk")
            try:
                fit(session, star)
                session.commit()
            except Exception:  # noqa: BLE001 - a failed fit must not lose or hide the fetched star
                session.rollback()
                logger.exception("SED fit of %s failed after its first import", star.main_id)
    session.commit()
    return star


def refresh_star(
    session: Session,
    name: str,
    *,
    query: QueryFunction | None = None,
    catalogs: list[Catalog] | None = None,
    max_age_days: float | None = None,
    progress: Callable[[str], None] | None = None,
    **fetch_options: float,
) -> Star:
    """Query the catalogs again for a stored star and recompute its adopted values.

    By default every catalog is queried and its earlier fetch (and the rows it produced) replaced, including
    after an earlier error. With `max_age_days` a catalog fetched within that many days that did not fail is
    kept as it is (the cache; `cache_days()` is the usual value), which spares the services on big batches.
    Raises LookupError if the star is not stored; use `get_or_fetch_star` first.
    """
    star = find_star_by_name(session, name)
    if star is None:
        raise LookupError(f"star {name!r} is not in the database")
    _fetch_and_adopt(
        session, star, catalogs, query, fetch_options, max_age_days=max_age_days, progress=progress
    )
    session.commit()
    return star


def known_names(session: Session, star: Star) -> list[str]:
    """Every stored name of a star, for display."""
    return list(session.scalars(select(Alias.name).where(Alias.star_id == star.id).order_by(Alias.name)))


class UnknownColumnError(ValueError):
    """A filter or sort named a column the group table does not have."""


class UnknownSurveyError(ValueError):
    """A filter named a survey that is not defined."""


def resolve_names(session: Session, names: Sequence[str]) -> tuple[set[int], list[str]]:
    """The ids of the stored stars called `names` (any stored spelling) and the names that are not stored."""
    ids, missing = set(), []
    for name in names:
        star = find_star_by_name(session, name)
        if star is None:
            missing.append(name)
        else:
            ids.add(star.id)
    return ids, missing


MAX_PAGE_SIZE = 1000


def filtered_stars(
    session: Session,
    *,
    minimum: Mapping[str, float] | None = None,
    maximum: Mapping[str, float] | None = None,
    equals: Mapping[str, object] | None = None,
    present: Sequence[str] = (),
    name_contains: str | None = None,
    survey: str | None = None,
    name_list: Sequence[str] | None = None,
    sort: str | None = None,
    descending: bool = False,
) -> pd.DataFrame:
    """The group table (`db.wide_table`) with the filters applied and the rows sorted; `star_id` is a column.

    `minimum` / `maximum` bound numeric columns (inclusive; a star with no value in that column is left out),
    `equals` matches a column exactly (text, flag or number), `present` keeps only stars that have a value in
    each listed column, and `name_contains` matches part of the main id or any alias, case-insensitively.
    `survey` keeps the stars of that survey (its key or alias, subsets included) and `name_list` the stored
    stars with those names. Rows are sorted by `sort` with empty values last. Raises UnknownColumnError for a
    column that is not in the table and UnknownSurveyError for a survey that is not defined.
    """
    table = wide_table(session).reset_index()
    for names in (minimum or {}, maximum or {}, equals or {}, present, [sort] if sort else []):
        for column in names:
            if column not in table.columns:
                raise UnknownColumnError(column)
    mask = pd.Series(True, index=table.index)
    for column, bound in (minimum or {}).items():
        mask &= pd.to_numeric(table[column], errors="coerce") >= bound
    for column, bound in (maximum or {}).items():
        mask &= pd.to_numeric(table[column], errors="coerce") <= bound
    for column, value in (equals or {}).items():
        mask &= table[column] == value
    for column in present:
        mask &= table[column].notna()
    if name_contains:
        wanted = normalize_name(name_contains)
        matching = {
            star_id
            for (star_id,) in session.execute(
                select(Alias.star_id).where(Alias.name_normalized.contains(wanted, autoescape=True))
            )
        }
        mask &= table["star_id"].isin(matching) | table["main_id"].map(lambda m: wanted in normalize_name(m))
    if survey:
        chosen = find_survey(session, survey)
        if chosen is None:
            raise UnknownSurveyError(survey)
        mask &= table["star_id"].isin(survey_star_ids(session, chosen))
    if name_list is not None:
        mask &= table["star_id"].isin(resolve_names(session, name_list)[0])
    table = table[mask]
    if sort:
        table = table.sort_values(sort, ascending=not descending, na_position="last", kind="stable")
    return table


def _records(table: pd.DataFrame) -> list[dict[str, object]]:
    """Rows as dicts of plain Python values, with None for missing ones."""
    return table.astype(object).where(table.notna(), None).to_dict("records")


def _keep_columns(table: pd.DataFrame, columns: Sequence[str] | None) -> pd.DataFrame:
    """Only `columns` (plus star_id and main_id, always first); raises UnknownColumnError for a bad name."""
    if columns is None:
        return table
    for column in columns:
        if column not in table.columns:
            raise UnknownColumnError(column)
    return table[list(dict.fromkeys(["star_id", "main_id", *columns]))]


def query_stars(
    session: Session,
    *,
    columns: Sequence[str] | None = None,
    limit: int = 100,
    offset: int = 0,
    **filters: object,
) -> tuple[int, list[dict[str, object]]]:
    """Filter the group table (see `filtered_stars` for the filters) and return (number of matches, one page).

    The page holds `limit` rows (at most MAX_PAGE_SIZE) from `offset`, with only `columns` when given. Each
    row carries `star_id`; missing values are None.
    """
    table = filtered_stars(session, **filters)  # type: ignore[arg-type]
    page = _keep_columns(table.iloc[offset : offset + min(limit, MAX_PAGE_SIZE)], columns)
    return len(table), _records(page)


def star_points(session: Session, columns: Sequence[str], **filters: object) -> dict[str, list[object]]:
    """All matching stars as one list of values per column, for plotting (star_id and main_id come first).

    Unlike `query_stars` there is no paging; columns of values are also much smaller than rows.
    """
    table = _keep_columns(filtered_stars(session, **filters), columns)  # type: ignore[arg-type]
    rows = _records(table)
    return {name: [row[name] for row in rows] for name in table.columns}


def stars_csv(session: Session, columns: Sequence[str] | None = None, **filters: object) -> str:
    """All matching stars as CSV text (header row, empty cells for missing values)."""
    table = _keep_columns(filtered_stars(session, **filters), columns)  # type: ignore[arg-type]
    return table.to_csv(index=False)


def table_schema(session: Session) -> list[dict[str, str]]:
    """Every column of the group table with its kind (number, flag or text) and where it comes from
    (star, disk or measurement), for building filter and plot controls."""
    table = wide_table(session).reset_index()
    star_columns = set(STAR_FIELDS)
    schema = []
    for name in table.columns:
        values = table[name].dropna()
        if values.empty:
            kind = "number"
        elif pd.api.types.is_bool_dtype(values) or values.map(lambda v: isinstance(v, bool)).all():
            kind = "flag"
        elif (
            pd.api.types.is_numeric_dtype(values)
            or values.map(lambda v: isinstance(v, int | float) and not isinstance(v, bool)).all()
        ):
            kind = "number"  # numbers can also sit in an object column, when some rows are missing
        else:
            kind = "text"
        origin = (
            "star"
            if name in star_columns or name in ("star_id", "main_id")
            else ("disk" if name.startswith("disk_") else "measurement")
        )
        schema.append({"name": name, "kind": kind, "origin": origin})
    return schema


def _dump(row: object, leave_out: tuple[str, ...] = ()) -> dict[str, object]:
    """The columns of an ORM row as JSON-ready values (ids that only link tables are left out)."""
    skip = {"id", "star_id", "fetch_id", "disk_id", *leave_out}
    values: dict[str, object] = {}
    for column in inspect(type(row)).columns:
        if column.key in skip:
            continue
        value = getattr(row, column.key)
        values[column.key] = value.isoformat() if isinstance(value, datetime) else value
    return values


def star_detail(session: Session, star: Star) -> dict[str, object]:
    """Everything stored for a star: adopted values, names, catalog fetches, photometry, measurements, disks
    with their resolved observations, and the SED fits. Plain dicts and lists, ready to serialise."""
    fits = session.scalars(
        select(SedFit).where(SedFit.star_id == star.id).order_by(SedFit.kind, SedFit.component)
    )
    stellar = session.scalars(select(StellarFit).where(StellarFit.star_id == star.id)).first()
    vizier_ids = {
        c.key: c.vizier_id for c in load_catalogs() if c.service == "vizier"
    }  # None for other sources
    return {
        "star": {"star_id": star.id, **_dump(star, ("simbad_oid",))},
        "aliases": [a.name for a in sorted(star.aliases, key=lambda a: a.name)],
        "catalog_fetches": [
            {**_dump(f), "vizier_id": vizier_ids.get(f.catalog)}
            for f in sorted(star.fetches, key=lambda f: f.catalog)
        ],
        "photometry": [_dump(p) for p in sorted(star.photometry, key=lambda p: p.wavelength_um)],
        "measurements": [_dump(m) for m in sorted(star.measurements, key=lambda m: (m.parameter, m.catalog))],
        "disks": [
            {**_dump(d), "observations": [_dump(o) for o in sorted(d.observations, key=lambda o: o.regime)]}
            for d in sorted(star.disks, key=lambda d: (not d.is_primary, d.component))
        ],
        "stellar_fit": None if stellar is None else _dump(stellar),
        "sed_fits": [_dump(fit) for fit in fits],
        "filter_warnings": missing_filters(star),
    }


def missing_filters(star: Star) -> list[str]:
    """Photometry bands the SED fit uses that have no filter in the library, so the fit takes the model at
    the band's wavelength instead of integrating it over the filter. Add the filters to fix this."""
    from avalanchedb.filters.bands import missing_bands
    from avalanchedb.sed.fit import fit_photometry_rows
    from avalanchedb.sed.stellar import STELLAR_MIN_UM

    rows = fit_photometry_rows(star)
    return missing_bands(p.band for p in rows if p.wavelength_um >= STELLAR_MIN_UM)


__all__ = [
    "UnknownColumnError",
    "adopt_astrometry",
    "cache_days",
    "default_catalogs",
    "get_or_fetch_star",
    "known_names",
    "missing_filters",
    "fetch_summary",
    "filtered_stars",
    "fresh_catalog_keys",
    "query_stars",
    "refresh_star",
    "star_detail",
    "star_points",
    "stars_csv",
    "table_schema",
]
