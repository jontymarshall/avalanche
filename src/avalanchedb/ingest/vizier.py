"""VizieR catalog fetch: cone-search around a star, take the nearest source, store its values.

Every (star, catalog) query leaves one `catalog_fetches` row: matched, no_match (nothing within the match
radius) or error. Catalog-derived rows link to it, so a refresh is "delete the fetch, query again".

Column names in config/catalogs.yaml are the names astroquery returns (VizieR's own, e.g. `<Vmag>`).
Catalogs with `service: tap` (Gaia DR3) are read by ADQL from a TAP service, with candidates moved back to
J2000 by their proper motion before matching. VizieR cones use the catalogs' own J2000 positions, so only a
catalog without those could miss a fast-moving star.
"""

import logging
import math
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urlparse

import numpy as np
from astropy.table import Row, Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.catalogs import Catalog, ColumnMapping, flux_to_jy, load_references
from avalanchedb.ingest.limits import limiter
from avalanchedb.models import CatalogFetch, Measurement, Photometry, Star

logger = logging.getLogger(__name__)

# VizieR servers (comma-separated, tried in turn) and URL scheme. The Harvard mirror is the default (the CDS
# server in Strasbourg is `vizier.cds.unistra.fr`); some networks block HTTPS to VizieR hosts, e.g.
#   AVALANCHEDB_VIZIER_SERVER=vizier.nao.ac.jp,vizier.china-vo.org AVALANCHEDB_VIZIER_SCHEME=http
# Mirrors hold different catalogs, and a mirror whose database is down still answers "200 OK" with an empty
# table and an error message inside it, so `_check_response` turns those into errors (not "no match").
DEFAULT_VIZIER_SERVER = "vizier.cfa.harvard.edu"

# (catalog, ra_deg, dec_deg) -> table of sources inside the match radius, with a "_r" column (arcsec), or None
QueryFunction = Callable[[Catalog, float, float], Table | None]
Transform = Callable[[dict[str, float]], dict[str, float]]


class VizierError(RuntimeError):
    """VizieR could not be reached or returned something unusable."""


def tycho2_to_johnson(values: dict[str, float]) -> dict[str, float]:
    """Tycho-2 BT/VT to Johnson B/V, as in pysed.py: V = VT - 0.090 (BT-VT); B = V + 0.850 (BT-VT)."""
    b_minus_v = values["BTmag"] - values["VTmag"]
    v_mag = values["VTmag"] - 0.090 * b_minus_v
    return {"BTmag": v_mag + 0.850 * b_minus_v, "VTmag": v_mag}


TRANSFORMS: dict[str, Transform] = {"tycho2_to_johnson": tycho2_to_johnson}


def _servers() -> list[str]:
    configured = os.environ.get("AVALANCHEDB_VIZIER_SERVER") or DEFAULT_VIZIER_SERVER  # empty counts as unset
    return [server.strip() for server in configured.split(",") if server.strip()]


def _make_client(server: str, row_limit: int = 50):
    """An astroquery VizieR client for one server, honouring AVALANCHEDB_VIZIER_SCHEME."""
    from astroquery.vizier import VizierClass

    scheme = os.environ.get("AVALANCHEDB_VIZIER_SCHEME", "https")

    class _Client(VizierClass):
        def _server_to_url(self, return_type: str = "votable") -> str:
            return f"{scheme}://{self.VIZIER_SERVER}/viz-bin/{return_type}"

    client = _Client(columns=["**", "_r"], row_limit=row_limit)
    client.VIZIER_SERVER = server
    client.TIMEOUT = 60
    return client


def check_response(text: str) -> None:
    """Raise if a VizieR VOTable reports a server-side failure and carries no data rows."""
    if "<TR>" not in text and ("STDB_ERR" in text or "ERROR" in text):
        raise VizierError("database unavailable or catalog not hosted")


def read_response(client, response) -> object:  # noqa: ANN001
    """The tables of a VizieR response, or a VizierError that says why there are none: an HTTP error status
    (a mirror that is down answers "500 Internal Server Error"), a server-side failure inside a "200 OK"
    page, or a page that is not a table at all."""
    if getattr(response, "status_code", 200) != 200:
        raise VizierError(f"HTTP {response.status_code}")
    check_response(response.text)
    tables = client._parse_result(response)
    if tables is None:
        raise VizierError("unreadable response")
    return tables


def _on_each_server(action: Callable[[str], Table | None]) -> Table | None:
    """Run `action(server)` on each configured server until one answers without error."""
    failures = []
    for server in _servers():
        try:
            with limiter(f"vizier:{server}").slot():
                return action(server)
        except Exception as error:  # noqa: BLE001 - requests/astroquery raise many unrelated types
            failures.append(f"{server}: {type(error).__name__}: {str(error)[:80]}")
    raise VizierError("; ".join(failures))


def _run_cone_query(catalog: Catalog, ra_deg: float, dec_deg: float) -> Table | None:
    """The only place in this module that touches the network (with the column-listing helpers)."""
    if catalog.service == "tap":
        return _run_tap_query(catalog, ra_deg, dec_deg)

    import astropy.units as u
    from astropy.coordinates import SkyCoord

    position = SkyCoord(ra_deg * u.deg, dec_deg * u.deg)

    def on_server(server: str) -> Table | None:
        client = _make_client(server)
        response = client.query_region_async(
            position, radius=catalog.match_radius_arcsec * u.arcsec, catalog=catalog.vizier_id
        )
        result = read_response(client, response)
        if len(result) == 0:  # type: ignore[arg-type]
            return None
        return result[catalog.vizier_id] if catalog.vizier_id in result else result[0]

    return _on_each_server(on_server)


# Gaia and similar archives: search this much wider than the match radius, then match after epoch propagation.
TAP_SEARCH_PADDING_ARCSEC = 30.0
TAP_MAX_ROWS = 200
# A fast star can be outside the cone above by the catalog's epoch (HD 16160 moves 2.3 arcsec a year,
# 37 arcsec by Gaia's 2016): sources this fast are also taken from a much wider cone. They are rare, so
# the row limit is not at risk. 200 arcsec covers 12 arcsec a year (Barnard's star: 10.4).
TAP_FAST_MOVER_MASYR = 1500.0
TAP_FAST_MOVER_RADIUS_ARCSEC = 200.0
J2000 = 2000.0


def build_adql(catalog: Catalog, ra_deg: float, dec_deg: float) -> str:
    """ADQL cone search around (ra, dec). Selects position and proper motion too, needed for matching."""
    aliases = {s.rsplit(" AS ", 1)[1].strip() for s in catalog.tap_select if " AS " in s}
    names = ["ra", "dec", "pmra", "pmdec"]
    if catalog.id_column:
        names.append(catalog.id_column)
    for column in catalog.columns:
        names += [c for c in (column.column, column.error_column, column.limit_column) if c]
    selected = [n for n in dict.fromkeys(names) if n not in aliases] + catalog.tap_select
    radius_deg = (catalog.match_radius_arcsec + TAP_SEARCH_PADDING_ARCSEC) / 3600.0
    wide_deg = TAP_FAST_MOVER_RADIUS_ARCSEC / 3600.0
    centre = f"{ra_deg:.8f}, {dec_deg:.8f}"
    inside = "1=CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', " + centre + ", {radius:.8f}))"
    fast = f"pmra*pmra + pmdec*pmdec > {TAP_FAST_MOVER_MASYR**2:.0f}"
    return (
        f"SELECT TOP {TAP_MAX_ROWS} {', '.join(selected)} FROM {catalog.tap_table} "
        f"WHERE {inside.format(radius=radius_deg)} OR ({inside.format(radius=wide_deg)} AND {fast})"
    )


def match_at_j2000(table: Table, catalog: Catalog, ra_deg: float, dec_deg: float) -> Table | None:
    """Add `_r` (arcsec from the star's J2000 position, after moving each source back to J2000) and keep the
    sources inside the match radius. Sources without a proper motion are not moved."""
    import astropy.units as u
    from astropy.coordinates import SkyCoord

    if len(table) == 0:
        return None
    years = J2000 - (catalog.epoch or J2000)  # negative: back in time
    cos_dec = np.cos(np.radians(np.asarray(table["dec"], dtype=float)))
    pm_ra = np.ma.filled(np.ma.asarray(table["pmra"], dtype=float), 0.0)  # mas/yr, includes cos(dec)
    pm_dec = np.ma.filled(np.ma.asarray(table["pmdec"], dtype=float), 0.0)
    ra = np.asarray(table["ra"], dtype=float) + pm_ra * years / 3.6e6 / cos_dec
    dec = np.asarray(table["dec"], dtype=float) + pm_dec * years / 3.6e6
    star = SkyCoord(ra_deg * u.deg, dec_deg * u.deg)
    separation = star.separation(SkyCoord(ra * u.deg, dec * u.deg)).arcsec
    keep = separation <= catalog.match_radius_arcsec
    if not keep.any():
        return None
    matched = table[keep]
    matched["_r"] = separation[keep]
    return matched


def _run_tap_query(catalog: Catalog, ra_deg: float, dec_deg: float) -> Table | None:
    import pyvo

    adql = build_adql(catalog, ra_deg, dec_deg)
    service = pyvo.dal.TAPService(str(catalog.tap_url))
    with limiter(f"tap:{urlparse(str(catalog.tap_url)).hostname}").slot():
        table = service.run_sync(adql, maxrec=TAP_MAX_ROWS).to_table()
    return match_at_j2000(table, catalog, ra_deg, dec_deg)


def list_tap_columns(catalog: Catalog) -> list[str]:
    """Column names the TAP table offers, plus the aliases of the configured extra select expressions."""
    import pyvo

    service = pyvo.dal.TAPService(str(catalog.tap_url))
    with limiter(f"tap:{urlparse(str(catalog.tap_url)).hostname}").slot():
        table = service.run_sync(f"SELECT TOP 1 * FROM {catalog.tap_table}", maxrec=1).to_table()
    aliases = [s.rsplit(" AS ", 1)[1].strip() for s in catalog.tap_select if " AS " in s]
    return [*table.colnames, *aliases]


def catalog_columns(catalog: Catalog) -> list[str]:
    """Columns available for a catalog from its own service (VizieR or TAP)."""
    return list_tap_columns(catalog) if catalog.service == "tap" else list_columns(catalog.vizier_id)


def list_columns(vizier_id: str) -> list[str]:
    """Column names VizieR returns for a catalog (via one arbitrary row): used to verify the config."""

    def on_server(server: str) -> Table | None:
        client = _make_client(server, row_limit=1)
        response = client.get_catalogs_async(vizier_id)
        tables = read_response(client, response)
        if len(tables) == 0:  # type: ignore[arg-type]
            raise VizierError(f"VizieR has no catalog {vizier_id!r}")
        return tables[vizier_id] if vizier_id in tables else tables[0]

    table = _on_each_server(on_server)
    assert table is not None
    return list(table.colnames)


def missing_columns(catalog: Catalog, available: list[str]) -> list[str]:
    """Configured columns (values, errors, limit flags) that the catalog does not have."""
    wanted: list[str] = []
    for column in catalog.columns:
        names = (column.column, column.error_column, column.limit_column, column.relative_to)
        names += (column.reference_column,)
        wanted += [c for c in names if c]
    return [name for name in dict.fromkeys(wanted) if name not in available]


RETRY_NUDGE_DEG = 1e-6


def _query_with_retries(
    query: QueryFunction, catalog: Catalog, ra_deg: float, dec_deg: float, *, attempts: int, backoff: float
) -> Table | None:
    for attempt in range(1, attempts + 1):
        try:
            # The Harvard mirror answers some exact cones with a database error ("Postgres connect error")
            # every time, while a cone a hair away works (II/59B at tau Cet, 2026-11-18). Each retry therefore
            # moves the centre by 1e-6 degrees (0.004 arcsec), far below any match radius.
            return query(catalog, ra_deg + (attempt - 1) * RETRY_NUDGE_DEG, dec_deg)
        except Exception as error:  # noqa: BLE001 - requests/astroquery raise many unrelated types
            logger.warning("VizieR %s failed (attempt %d/%d): %s", catalog.key, attempt, attempts, error)
            if attempt == attempts:
                raise VizierError(
                    str(error)
                ) from error  # the catalog id is shown beside it, not repeated here
            time.sleep(backoff * attempt)
    raise AssertionError("unreachable")


def _number(value: object) -> float | None:
    """A table cell as a float, or None for masked / NaN / non-numeric cells."""
    if value is None or np.ma.is_masked(value):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _transformed(row: Row, catalog: Catalog) -> dict[str, float | None]:
    """Raw value of every configured column, with named transforms applied (all inputs must be present)."""
    values = {
        column.column: _number(row[column.column])
        for column in catalog.columns
        if column.column in row.colnames
    }
    for name in {c.transform for c in catalog.columns if c.transform}:
        inputs = {c.column for c in catalog.columns if c.transform == name}
        if all(values.get(column) is not None for column in inputs):
            values.update(TRANSFORMS[name]({column: float(values[column]) for column in inputs}))  # type: ignore[arg-type]
        else:
            values.update({column: None for column in inputs})
    for column in catalog.columns:
        if column.relative_to and values.get(column.column) is not None:
            base = _number(row[column.relative_to]) if column.relative_to in row.colnames else None
            values[column.column] = None if base is None else values[column.column] + base  # type: ignore[operator]
    return values


@dataclass
class _Point:
    flux_jy: float
    flux_err_jy: float | None
    magnitude: float | None = None
    magnitude_err: float | None = None


def photometry_point(column: ColumnMapping, value: float, error: float | None) -> _Point | None:
    """Convert a catalog value to a flux point in Jy, or None when it should be dropped."""
    if column.zero_point_jy is not None:  # magnitude
        flux = column.zero_point_jy * 10 ** (-0.4 * value)
        flux_err = None if error is None else flux * 0.4 * math.log(10) * error
        point = _Point(flux, flux_err, magnitude=value, magnitude_err=error)
    else:
        assert column.wavelength_um is not None
        point = _Point(
            flux_to_jy(value, column.flux_unit, column.wavelength_um),
            None if error is None else flux_to_jy(error, column.flux_unit, column.wavelength_um),
        )
    if column.require_positive and (
        point.flux_jy <= 0 or point.flux_err_jy is None or point.flux_err_jy <= 0
    ):
        return None
    return point


def _point_bibcode(row: Row, column: ColumnMapping, catalog: Catalog) -> str:
    """The paper a photometry value comes from: the row's own reference, else the column's or catalog's."""
    name = column.reference_column
    if name and catalog.references_file and name in row.colnames and not np.ma.is_masked(row[name]):
        bibcode = load_references(catalog.references_file).get(str(row[name]).strip())
        if bibcode:
            return bibcode
    return column.bibcode or catalog.bibcode


def store_catalog_result(session: Session, star: Star, catalog: Catalog, table: Table | None) -> CatalogFetch:
    """Replace this catalog's earlier fetch for `star` with one built from `table` (None / empty = no match).

    The nearest source inside the match radius is used (rows are ranked by their `_r` column). Caller commits.
    """
    old = session.scalars(
        select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == catalog.key)
    ).first()
    if old is not None:
        session.delete(old)  # cascades to the measurements and photometry it produced
        session.flush()

    if table is None or len(table) == 0:
        fetch = CatalogFetch(star=star, catalog=catalog.key, status="no_match", n_candidates=0)
        session.add(fetch)
        return fetch

    row = table[int(np.argmin(table["_r"]))] if "_r" in table.colnames else table[0]
    source_id = None
    if (
        catalog.id_column
        and catalog.id_column in table.colnames
        and not np.ma.is_masked(row[catalog.id_column])
    ):
        source_id = str(row[catalog.id_column])
    fetch = CatalogFetch(
        star=star,
        catalog=catalog.key,
        status="matched",
        source_id=source_id,
        n_candidates=len(table),
        separation_arcsec=_number(row["_r"]) if "_r" in table.colnames else None,
    )
    session.add(fetch)

    values = _transformed(row, catalog)
    for column in catalog.columns:
        value = values.get(column.column)
        if value is None:
            continue
        error = _number(row[column.error_column]) if column.error_column in row.colnames else None
        if error is not None:
            error *= column.error_scale
        if column.min_error is not None:
            error = max(error or 0.0, column.min_error)
        if column.kind == "measurement":
            star.measurements.append(
                Measurement(
                    fetch=fetch,
                    parameter=str(column.parameter),
                    value=value,
                    error=error,
                    unit=column.unit,
                    catalog=catalog.key,
                    bibcode=catalog.bibcode,
                )
            )
            continue
        point = photometry_point(column, value, error)
        if point is None:
            continue
        flag = row[column.limit_column] if column.limit_column in row.colnames else ""
        is_limit = str(flag).strip() == "<"
        flux_err_jy = point.flux_err_jy
        if column.no_error_is_limit:
            if point.flux_jy <= 0:
                continue
            is_limit = is_limit or error is None
            flux_err_jy = flux_err_jy or None  # an error of zero is a rounded value, not a perfect one
        star.photometry.append(
            Photometry(
                fetch=fetch,
                band=str(column.band),
                wavelength_um=float(column.wavelength_um),  # type: ignore[arg-type]
                flux_jy=point.flux_jy,
                flux_err_jy=flux_err_jy,
                is_upper_limit=is_limit,
                magnitude=point.magnitude,
                magnitude_err=point.magnitude_err,
                catalog=catalog.key,
                bibcode=_point_bibcode(row, column, catalog),
            )
        )
    return fetch


def position_at_epoch(star: Star, epoch: float | None) -> tuple[float, float]:
    """The star's (ra, dec) in degrees moved from J2000 to `epoch` with its adopted proper motion.

    The proper motion is the adopted (Gaia) one, else SIMBAD's, which only serves for this search. Without a
    proper motion or an epoch the J2000 position is returned. `pm_ra_masyr` includes cos(dec).
    """
    if star.pm_ra_masyr is not None and star.pm_dec_masyr is not None:
        pm_ra, pm_dec = star.pm_ra_masyr, star.pm_dec_masyr
    else:
        pm_ra, pm_dec = star.simbad_pm_ra_masyr, star.simbad_pm_dec_masyr
    if epoch is None or pm_ra is None or pm_dec is None:
        return star.ra_deg, star.dec_deg
    years = epoch - J2000
    ra = star.ra_deg + pm_ra * years / 3.6e6 / math.cos(math.radians(star.dec_deg))
    dec = star.dec_deg + pm_dec * years / 3.6e6
    return ra, dec


def catalog_for_star(star: Star, catalog: Catalog) -> Catalog:
    """`catalog` with the match radius this star needs: wider by its proper motion over the catalog's epoch
    uncertainty (`Catalog.epoch_uncertainty_yr`), so that a fast mover observed a year or two from the nominal
    epoch is still found. The nearest source is used, as always."""
    pm_ra, pm_dec = star.pm_ra_masyr, star.pm_dec_masyr
    if pm_ra is None or pm_dec is None:
        pm_ra, pm_dec = star.simbad_pm_ra_masyr, star.simbad_pm_dec_masyr
    if not catalog.epoch_uncertainty_yr or pm_ra is None or pm_dec is None:
        return catalog
    extra = math.hypot(pm_ra, pm_dec) / 1000.0 * catalog.epoch_uncertainty_yr
    return catalog.model_copy(update={"match_radius_arcsec": catalog.match_radius_arcsec + extra})


def store_catalog_error(session: Session, star: Star, catalog: Catalog, message: str) -> CatalogFetch:
    """Replace this catalog's earlier fetch for `star` with one that records the error. Caller commits."""
    old = session.scalars(
        select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == catalog.key)
    ).first()
    if old is not None:
        session.delete(old)
        session.flush()
    fetch = CatalogFetch(star=star, catalog=catalog.key, status="error", error_message=message[:500])
    session.add(fetch)
    return fetch


def search_position(star: Star, catalog: Catalog) -> tuple[float, float]:
    """Where to search for the star: TAP catalogs match by moving each candidate to J2000, so they are
    searched at J2000; other catalogs at the star's position at their epoch."""
    if catalog.service == "tap":
        return star.ra_deg, star.dec_deg
    return position_at_epoch(star, catalog.epoch)


def query_catalog(
    catalog: Catalog,
    ra_deg: float,
    dec_deg: float,
    *,
    query: QueryFunction | None = None,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> tuple[Table | None, str | None]:
    """The network step of a fetch: (table, None) on success (None = no source), or (None, error message).

    It touches no database, so many of these can run in threads at once.
    """
    try:
        table = _query_with_retries(
            query or _run_cone_query, catalog, ra_deg, dec_deg, attempts=attempts, backoff=backoff_seconds
        )
    except VizierError as error:
        return None, str(error)
    return table, None


def fetch_catalog(
    session: Session,
    star: Star,
    catalog: Catalog,
    *,
    query: QueryFunction | None = None,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> CatalogFetch:
    """Query one catalog for one star and store the outcome. A failure is stored as status "error".

    `query` replaces the network call; tests use it to run offline. Caller commits.
    """
    ra, dec = search_position(star, catalog)
    table, error = query_catalog(
        catalog_for_star(star, catalog),
        ra,
        dec,
        query=query,
        attempts=attempts,
        backoff_seconds=backoff_seconds,
    )
    if error is not None:
        return store_catalog_error(session, star, catalog, error)
    return store_catalog_result(session, star, catalog, table)


DEFAULT_FETCH_WORKERS = 6
# progress(done, total, catalog key) after each catalog is stored
Progress = Callable[[int, int, str], None]


def fetch_workers() -> int:
    """How many catalogs are queried at once (AVALANCHEDB_FETCH_WORKERS, default 6); each service's rate
    limit still applies on top of this."""
    try:
        return max(int(os.environ.get("AVALANCHEDB_FETCH_WORKERS", DEFAULT_FETCH_WORKERS)), 1)
    except ValueError:
        return DEFAULT_FETCH_WORKERS


def fetch_all_catalogs(
    session: Session,
    star: Star,
    catalogs: list[Catalog],
    *,
    query: QueryFunction | None = None,
    workers: int | None = None,
    progress: Progress | None = None,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> list[CatalogFetch]:
    """Fetch every catalog that has columns configured (placeholders with `columns: []` are skipped).

    The catalogs are queried by up to `workers` threads at once (default `fetch_workers()`); the results
    are stored one at a time on the calling thread, which owns the session. `progress` is called after each
    catalog is stored. The fetches come back in the order of `catalogs`. Caller commits.
    """
    chosen = [catalog for catalog in catalogs if catalog.columns]
    positions = {catalog.key: search_position(star, catalog) for catalog in chosen}
    searches = {catalog.key: catalog_for_star(star, catalog) for catalog in chosen}  # read on this thread
    fetches: dict[str, CatalogFetch] = {}

    def run(catalog: Catalog) -> tuple[Table | None, str | None]:
        ra, dec = positions[catalog.key]
        return query_catalog(
            searches[catalog.key], ra, dec, query=query, attempts=attempts, backoff_seconds=backoff_seconds
        )

    def store(catalog: Catalog, table: Table | None, error: str | None) -> None:
        if error is not None:
            fetches[catalog.key] = store_catalog_error(session, star, catalog, error)
        else:
            fetches[catalog.key] = store_catalog_result(session, star, catalog, table)
        if progress is not None:
            progress(len(fetches), len(chosen), catalog.key)

    count = fetch_workers() if workers is None else max(workers, 1)
    if count == 1 or len(chosen) < 2:
        for catalog in chosen:
            store(catalog, *run(catalog))
    else:
        with ThreadPoolExecutor(
            max_workers=min(count, len(chosen)), thread_name_prefix="avalanchedb-fetch"
        ) as pool:
            pending = {pool.submit(run, catalog): catalog for catalog in chosen}
            for done in as_completed(pending):
                store(pending[done], *done.result())
    return [fetches[catalog.key] for catalog in chosen]
