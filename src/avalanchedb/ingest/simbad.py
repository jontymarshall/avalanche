"""SIMBAD name resolver: any identifier -> canonical star (oid, main_id, position, types, all names)."""

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from astropy.table import Table

from avalanchedb.ingest.limits import limiter

logger = logging.getLogger(__name__)

# One row per matched object. `ident` maps the typed name to an object, `ids` holds every known name
# joined by "|". SIMBAD compares identifiers case-insensitively and ignores extra whitespace.
ADQL_TEMPLATE = (
    "SELECT basic.oid, basic.main_id, basic.ra, basic.dec, basic.otype, basic.sp_type, "
    "basic.pmra, basic.pmdec, ids.ids "
    "FROM ident AS query_ident "
    "JOIN basic ON basic.oid = query_ident.oidref "
    "JOIN ids ON ids.oidref = basic.oid "
    "WHERE query_ident.id = '{name}'"
)

# SIMBAD server to query: the Harvard mirror by default (the same data as "simbad.cds.unistra.fr", Strasbourg,
# which some networks cannot reach). Override with AVALANCHEDB_SIMBAD_SERVER.
DEFAULT_SIMBAD_SERVER = "simbad.harvard.edu"

QueryFunction = Callable[[str], Table]


class StarNotFoundError(LookupError):
    """SIMBAD has no object with this name."""


class SimbadError(RuntimeError):
    """SIMBAD could not be reached or returned something unusable."""


@dataclass(frozen=True)
class SimbadStar:
    oid: int
    main_id: str
    ra_deg: float
    dec_deg: float
    object_type: str | None
    spectral_type: str | None
    identifiers: tuple[str, ...]  # every known name, including main_id
    # SIMBAD's proper motion (mas/yr, pm_ra includes cos(dec)): used only to move the search position of a
    # catalog, for stars that have no Gaia proper motion. Never adopted as the star's proper motion.
    pm_ra_masyr: float | None = None
    pm_dec_masyr: float | None = None


def _run_tap_query(adql: str) -> Table:
    """Send an ADQL query to SIMBAD. The only place in this module that touches the network."""
    from astroquery.simbad import Simbad

    client = Simbad()
    client.server = os.environ.get("AVALANCHEDB_SIMBAD_SERVER", DEFAULT_SIMBAD_SERVER)
    with limiter("simbad").slot():
        return client.query_tap(adql)


def _query_with_retries(adql: str, *, attempts: int, backoff_seconds: float) -> Table:
    for attempt in range(1, attempts + 1):
        try:
            return _run_tap_query(adql)
        except Exception as error:  # noqa: BLE001 - pyvo/requests raise many unrelated types
            logger.warning("SIMBAD query failed (attempt %d/%d): %s", attempt, attempts, error)
            if attempt == attempts:
                raise SimbadError(f"SIMBAD query failed after {attempts} attempts: {error}") from error
            time.sleep(backoff_seconds * attempt)
    raise AssertionError("unreachable")


def _text_or_none(value: object) -> str | None:
    if value is None or np.ma.is_masked(value):
        return None
    text = str(value).strip()
    return text or None


def _number_or_none(row: object, column: str) -> float | None:
    """The number in `column` of a result row, None if the column is missing, masked or not finite."""
    if column not in row.colnames:  # type: ignore[attr-defined]
        return None
    value = row[column]  # type: ignore[index]
    if value is None or np.ma.is_masked(value) or not np.isfinite(float(value)):
        return None
    return float(value)


def parse_simbad_row(table: Table) -> SimbadStar:
    """Convert the first row of a SIMBAD result table into a `SimbadStar`."""
    if len(table) == 0:
        raise StarNotFoundError("no match in SIMBAD")
    if len(table) > 1:
        # Should not happen: one identifier belongs to one object. Take the first, but make it visible.
        logger.warning("SIMBAD returned %d rows for one name; using the first", len(table))
    row = table[0]

    ra, dec = row["ra"], row["dec"]
    if np.ma.is_masked(ra) or np.ma.is_masked(dec):
        raise SimbadError(f"SIMBAD object {row['main_id']!r} has no coordinates")

    main_id = " ".join(str(row["main_id"]).split())
    names = [" ".join(name.split()) for name in (_text_or_none(row["ids"]) or "").split("|")]
    identifiers = tuple(dict.fromkeys([main_id, *(name for name in names if name)]))  # unique, ordered

    return SimbadStar(
        oid=int(row["oid"]),
        main_id=main_id,
        ra_deg=float(ra),
        dec_deg=float(dec),
        object_type=_text_or_none(row["otype"]),
        spectral_type=_text_or_none(row["sp_type"]),
        identifiers=identifiers,
        pm_ra_masyr=_number_or_none(row, "pmra"),
        pm_dec_masyr=_number_or_none(row, "pmdec"),
    )


def resolve_name(
    name: str,
    *,
    query: QueryFunction | None = None,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> SimbadStar:
    """Resolve a star name (e.g. "HD 10647", "q1 Eri") to its canonical SIMBAD record.

    Raises StarNotFoundError if SIMBAD does not know the name, SimbadError on network or service failure.
    `query` replaces the network call; tests use it to run offline.
    """
    cleaned = " ".join(name.split())
    if not cleaned:
        raise ValueError("star name is empty")
    adql = ADQL_TEMPLATE.format(name=cleaned.replace("'", "''"))  # escape quotes for ADQL

    if query is None:
        table = _query_with_retries(adql, attempts=attempts, backoff_seconds=backoff_seconds)
    else:
        table = query(adql)
    return parse_simbad_row(table)
