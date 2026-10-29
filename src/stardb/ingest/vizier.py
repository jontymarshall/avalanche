"""VizieR catalog fetch: cone-search around a star, take the nearest source, store its values.

Every (star, catalog) query leaves one `catalog_fetches` row: matched, no_match (nothing within the match
radius) or error. Catalog-derived rows link to it, so a refresh is "delete the fetch, query again".

Column names in config/catalogs.yaml are astroquery's (sanitised) names, e.g. `F_3.6_` for VizieR's `F(3.6)`.
Known limit: the cone is centred on SIMBAD's J2000 position and the match radius is small, so fast-moving
stars may miss catalogs observed many years from J2000 (Gaia DR3 is epoch 2016).
"""

import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from astropy.table import Row, Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from stardb.catalogs import Catalog, ColumnMapping, flux_to_jy
from stardb.models import CatalogFetch, Measurement, Photometry, Star

logger = logging.getLogger(__name__)

# VizieR mirrors (comma-separated, tried in turn) and URL scheme. The CDS server is the default; some networks
# only reach a mirror, and some block HTTPS to VizieR hosts, e.g.
#   STARDB_VIZIER_SERVER=vizier.nao.ac.jp,vizier.china-vo.org STARDB_VIZIER_SCHEME=http
# Mirrors hold different catalogs, and a mirror whose database is down still answers "200 OK" with an empty
# table and an error message inside it, so `_check_response` turns those into errors (not "no match").
DEFAULT_VIZIER_SERVER = "vizier.cds.unistra.fr"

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
    configured = os.environ.get("STARDB_VIZIER_SERVER", DEFAULT_VIZIER_SERVER)
    return [server.strip() for server in configured.split(",") if server.strip()]


def _make_client(server: str, row_limit: int = 50):
    """An astroquery VizieR client for one server, honouring STARDB_VIZIER_SCHEME."""
    from astroquery.vizier import VizierClass

    scheme = os.environ.get("STARDB_VIZIER_SCHEME", "https")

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
        raise VizierError("VizieR server reported an error (database unavailable or catalog not hosted)")


def _on_each_server(action: Callable[[str], Table | None]) -> Table | None:
    """Run `action(server)` on each configured server until one answers without error."""
    failures = []
    for server in _servers():
        try:
            return action(server)
        except Exception as error:  # noqa: BLE001 - requests/astroquery raise many unrelated types
            failures.append(f"{server}: {type(error).__name__}: {str(error)[:80]}")
    raise VizierError("; ".join(failures))


def _run_cone_query(catalog: Catalog, ra_deg: float, dec_deg: float) -> Table | None:
    """The only place in this module that touches the network (with `list_columns`)."""
    import astropy.units as u
    from astropy.coordinates import SkyCoord

    position = SkyCoord(ra_deg * u.deg, dec_deg * u.deg)

    def on_server(server: str) -> Table | None:
        client = _make_client(server)
        response = client.query_region_async(
            position, radius=catalog.match_radius_arcsec * u.arcsec, catalog=catalog.vizier_id
        )
        check_response(response.text)
        result = client._parse_result(response)
        if len(result) == 0:
            return None
        return result[catalog.vizier_id] if catalog.vizier_id in result else result[0]

    return _on_each_server(on_server)


def list_columns(vizier_id: str) -> list[str]:
    """Column names VizieR returns for a catalog (via one arbitrary row): used to verify the config."""

    def on_server(server: str) -> Table | None:
        client = _make_client(server, row_limit=1)
        response = client.get_catalogs_async(vizier_id)
        check_response(response.text)
        tables = client._parse_result(response)
        if len(tables) == 0:
            raise VizierError(f"VizieR has no catalog {vizier_id!r}")
        return tables[vizier_id] if vizier_id in tables else tables[0]

    table = _on_each_server(on_server)
    assert table is not None
    return list(table.colnames)


def missing_columns(catalog: Catalog, available: list[str]) -> list[str]:
    """Configured columns (values, errors, limit flags) that the catalog does not have."""
    wanted: list[str] = []
    for column in catalog.columns:
        wanted += [c for c in (column.column, column.error_column, column.limit_column) if c]
    return [name for name in dict.fromkeys(wanted) if name not in available]


def _query_with_retries(
    query: QueryFunction, catalog: Catalog, ra_deg: float, dec_deg: float, *, attempts: int, backoff: float
) -> Table | None:
    for attempt in range(1, attempts + 1):
        try:
            return query(catalog, ra_deg, dec_deg)
        except Exception as error:  # noqa: BLE001 - requests/astroquery raise many unrelated types
            logger.warning("VizieR %s failed (attempt %d/%d): %s", catalog.key, attempt, attempts, error)
            if attempt == attempts:
                raise VizierError(f"{catalog.vizier_id}: {error}") from error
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
    fetch = CatalogFetch(
        star=star,
        catalog=catalog.key,
        status="matched",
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
        star.photometry.append(
            Photometry(
                fetch=fetch,
                band=str(column.band),
                wavelength_um=float(column.wavelength_um),  # type: ignore[arg-type]
                flux_jy=point.flux_jy,
                flux_err_jy=point.flux_err_jy,
                is_upper_limit=str(flag).strip() == "<",
                magnitude=point.magnitude,
                magnitude_err=point.magnitude_err,
                catalog=catalog.key,
                bibcode=catalog.bibcode,
            )
        )
    return fetch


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
    try:
        table = _query_with_retries(
            query or _run_cone_query,
            catalog,
            star.ra_deg,
            star.dec_deg,
            attempts=attempts,
            backoff=backoff_seconds,
        )
    except VizierError as error:
        old = session.scalars(
            select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == catalog.key)
        ).first()
        if old is not None:
            session.delete(old)
            session.flush()
        fetch = CatalogFetch(star=star, catalog=catalog.key, status="error", error_message=str(error)[:500])
        session.add(fetch)
        return fetch
    return store_catalog_result(session, star, catalog, table)


def fetch_all_catalogs(
    session: Session,
    star: Star,
    catalogs: list[Catalog],
    *,
    query: QueryFunction | None = None,
    **kwargs: float,
) -> list[CatalogFetch]:
    """Fetch every catalog that has columns configured (placeholders with `columns: []` are skipped)."""
    return [
        fetch_catalog(session, star, catalog, query=query, **kwargs)
        for catalog in catalogs
        if catalog.columns
    ]
