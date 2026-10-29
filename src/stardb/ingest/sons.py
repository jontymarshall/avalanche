"""JCMT SCUBA-2 SONS survey photometry (Holland et al. 2017, Table 2), read from a CSV.

The CSV (config/sons_table2.csv) was made with `parse_table2_text` from the text of Table 2 in the paper
(arXiv:1706.01218, pages 9-10). Per target it holds the 850 and 450 micron flux densities in mJy. A "<" in the
paper marks an upper limit: 3 sigma at 850 um and 5 sigma at 450 um; the value is then the limit itself.

Five targets whose 850 um peak is offset from the star and "likely a background object" appear in the paper in
brackets, e.g. "(8.8±0.9)". They are not disc detections and are left out of the CSV.
"""

import csv
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from stardb.catalogs import DEFAULT_CATALOGS_PATH
from stardb.ingest.pipeline import store_star
from stardb.ingest.reasons import simbad_name
from stardb.ingest.simbad import SimbadStar, StarNotFoundError, resolve_name
from stardb.models import CatalogFetch, Photometry, Star

logger = logging.getLogger(__name__)

CATALOG_KEY = "sons"
SONS_BIBCODE = "2017MNRAS.470.3606H"
DEFAULT_SONS_PATH = DEFAULT_CATALOGS_PATH.parent / "sons_table2.csv"

# band name, wavelength in microns, significance of an upper limit
BANDS = {"850": ("SCUBA2.850", 850.0, 3.0), "450": ("SCUBA2.450", 450.0, 5.0)}

CSV_COLUMNS = [
    "name",
    "disc",
    "flux850_mjy",
    "err850_mjy",
    "limit850",
    "flux450_mjy",
    "err450_mjy",
    "limit450",
]

Resolver = Callable[[str], SimbadStar]

# <prefix: HD number and other names> <hours> <P/E/dash> <850 flux> <450 flux> <notes>
_ROW = re.compile(
    r"^(?P<prefix>.*?)\s*(?P<hours>\d+\.\d)\s+(?P<disc>[PE–-])\s+"
    r"(?P<f850>\(?<?[\d.]+(?:±[\d.]+)?\)?)\s+(?P<f450><?[\d.]+(?:±[\d.]+)?)(?:\s.*)?$"
)


@dataclass(frozen=True)
class SonsRow:
    name: str  # a name SIMBAD understands, e.g. "HD 377"
    disc: str  # "P" point-like, "E" extended, "" none, at 850 um
    flux850_mjy: float
    err850_mjy: float | None
    limit850: bool
    flux450_mjy: float
    err450_mjy: float | None
    limit450: bool


def _flux(text: str) -> tuple[float, float | None, bool]:
    """ "5.3±1.0" -> (5.3, 1.0, False); "<90" -> (90.0, None, True)."""
    is_limit = text.startswith("<")
    value, _, error = text.lstrip("<").partition("±")
    return float(value), (float(error) if error else None), is_limit


def _target_name(prefix: str) -> str:
    """First token of the "HD number / other names" text: a bare number is an HD number."""
    first = prefix.split()[0]
    return f"HD {first}" if first.isdigit() else simbad_name(first.split(";")[0])


def parse_table2_text(text: str) -> list[SonsRow]:
    """Parse text lines copied from Table 2. Lines that are not table rows, and bracketed (background) fluxes,
    are skipped."""
    rows = []
    for line in text.splitlines():
        match = _ROW.match(line.strip())
        if match is None or not match["prefix"].strip() or match["f850"].startswith("("):
            continue
        flux850, err850, limit850 = _flux(match["f850"])
        flux450, err450, limit450 = _flux(match["f450"])
        disc = match["disc"] if match["disc"] in "PE" else ""
        rows.append(
            SonsRow(_target_name(match["prefix"]), disc, flux850, err850, limit850, flux450, err450, limit450)
        )
    return rows


def write_csv(rows: list[SonsRow], path: Path = DEFAULT_SONS_PATH) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        for r in rows:
            writer.writerow(
                [r.name, r.disc, r.flux850_mjy, r.err850_mjy, int(r.limit850)]
                + [r.flux450_mjy, r.err450_mjy, int(r.limit450)]
            )


def read_csv(path: Path = DEFAULT_SONS_PATH) -> list[SonsRow]:
    def number(text: str) -> float | None:
        return float(text) if text else None

    with path.open(newline="", encoding="utf-8") as handle:
        return [
            SonsRow(
                r["name"],
                r["disc"],
                float(r["flux850_mjy"]),
                number(r["err850_mjy"]),
                r["limit850"] == "1",
                float(r["flux450_mjy"]),
                number(r["err450_mjy"]),
                r["limit450"] == "1",
            )
            for r in csv.DictReader(handle)
        ]


def store_sons_row(session: Session, star: Star, row: SonsRow) -> None:
    """Replace the SONS photometry of `star` with the values in `row`. Caller commits."""
    old_fetch = session.scalars(
        select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == CATALOG_KEY)
    ).first()
    if old_fetch is not None:
        session.delete(old_fetch)  # cascades to its photometry
        session.flush()

    fetch = CatalogFetch(star=star, catalog=CATALOG_KEY, status="matched", source_id=row.name)
    session.add(fetch)
    for key, flux, error, is_limit in [
        ("850", row.flux850_mjy, row.err850_mjy, row.limit850),
        ("450", row.flux450_mjy, row.err450_mjy, row.limit450),
    ]:
        band, wavelength_um, sigma = BANDS[key]
        star.photometry.append(
            Photometry(
                fetch=fetch,
                band=band,
                wavelength_um=wavelength_um,
                flux_jy=flux * 1e-3,
                flux_err_jy=None if error is None else error * 1e-3,
                is_upper_limit=is_limit,
                upper_limit_sigma=sigma if is_limit else None,
                catalog=CATALOG_KEY,
                bibcode=SONS_BIBCODE,
            )
        )


@dataclass
class SonsReport:
    stored: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # target -> reason


def ingest_sons(session: Session, rows: list[SonsRow], resolver: Resolver = resolve_name) -> SonsReport:
    """Resolve each target via SIMBAD and store its SONS photometry. Failed targets are reported."""
    report = SonsReport()
    for row in rows:
        try:
            star = store_star(session, resolver(row.name), queried_name=row.name)
            session.flush()
            store_sons_row(session, star, row)
        except (StarNotFoundError, RuntimeError) as error:  # SimbadError is a RuntimeError
            logger.warning("SONS target %s skipped: %s", row.name, error)
            report.failed[row.name] = str(error)
            continue
        report.stored.append(row.name)
    session.commit()
    return report
