"""JCMT SCUBA-2 SONS survey photometry (Holland et al. 2017, Table 2), read from a CSV.

The CSV (config/sons_table2.csv) was made with `parse_table2_text` from the text of Table 2 in the paper
(arXiv:1706.01218, pages 9-10). Per target it holds the 850 and 450 micron flux densities in mJy. A "<" in the
paper marks an upper limit: 3 sigma at 850 um and 5 sigma at 450 um; the value is then the limit itself.

Table 3 (radius from the image fit, an upper limit for unresolved discs) and Table 4 (the 16 resolved discs,
with inclination and position angle) give the resolved geometry, kept in config/sons_geometry.csv. Radii are
in au, angles in degrees; `parse_table3_text` / `parse_table4_text` read them from the paper's text.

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

from avalanchedb.catalogs import DEFAULT_CATALOGS_PATH
from avalanchedb.db import refresh_star_orientation
from avalanchedb.ingest.pipeline import store_star
from avalanchedb.ingest.reasons import simbad_name
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError, resolve_name
from avalanchedb.models import CatalogFetch, Disk, DiskObservation, Photometry, Star

logger = logging.getLogger(__name__)

CATALOG_KEY = "sons"
SONS_BIBCODE = "2017MNRAS.470.3606H"
DEFAULT_SONS_PATH = DEFAULT_CATALOGS_PATH.parent / "sons_table2.csv"
DEFAULT_GEOMETRY_PATH = DEFAULT_CATALOGS_PATH.parent / "sons_geometry.csv"
# Table 3 labels that SIMBAD does not know, mapped to a name it does
NAME_FIXES = {"CEAnt": "TWA 7"}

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


# --- Tables 3 and 4: resolved geometry ---

GEOMETRY_COLUMNS = [
    "name",
    "wavelength_um",
    "radius_au",
    "radius_err_au",
    "radius_is_upper_limit",
    "inclination_deg",
    "inclination_err_deg",
    "inclination_is_lower_limit",
    "position_angle_deg",
    "position_angle_err_deg",
]

_NUMBER = r"[\d.]+(?:\u00b1[\d.]+)?"
# HD, other names, waveband, major, minor, deconvolved radius ("), R_fit (au), inclination, position angle
_TABLE4_ROW = re.compile(
    rf"^(?:(?P<prefix>.*?)\s+)?(?P<waveband>450|850)\s+{_NUMBER}\s+<?{_NUMBER}\s+{_NUMBER}\s+"
    rf"(?P<radius>{_NUMBER})\s+(?P<inclination>(?:\(cid:62\))?{_NUMBER})\s+(?P<pa>{_NUMBER})$"
)
_RADIUS = re.compile(r"^(?P<limit><)?(?P<value>[\d.]+)(?:\u00b1(?P<error>[\d.]+))?(?:\(\d\))?$")
_PLAIN = re.compile(r"^(?P<value>[\d.]+)(?:\u00b1(?P<error>[\d.]+))?$")
_GREATER_THAN = "(cid:62)"  # how the PDF text layer spells ">"


@dataclass(frozen=True)
class SonsGeometry:
    name: str
    wavelength_um: float  # of the image the radius was fitted in
    radius_au: float  # the limit itself when radius_is_upper_limit
    radius_err_au: float | None
    radius_is_upper_limit: bool
    inclination_deg: float | None
    inclination_err_deg: float | None
    inclination_is_lower_limit: bool
    position_angle_deg: float | None
    position_angle_err_deg: float | None


def _split_error(text: str) -> tuple[float, float | None]:
    match = _PLAIN.match(text)
    if match is None:
        raise ValueError(f"not a number: {text!r}")
    return float(match["value"]), (float(match["error"]) if match["error"] else None)


def _table_name(prefix: str) -> str:
    first = prefix.split()[0]
    return NAME_FIXES.get(first) or _target_name(prefix)


def parse_table4_text(text: str) -> list[SonsGeometry]:
    """Parse Table 4 (resolved discs). A row without a target (Vega's 850 um line) continues the previous."""
    rows: list[SonsGeometry] = []
    name = ""
    for line in text.splitlines():
        match = _TABLE4_ROW.match(line.strip())
        if match is None:
            continue
        if match["prefix"] and match["prefix"].strip():
            name = _table_name(match["prefix"])
        radius, radius_err = _split_error(match["radius"])
        is_lower = match["inclination"].startswith(_GREATER_THAN)
        inclination, inclination_err = _split_error(match["inclination"].removeprefix(_GREATER_THAN))
        angle, angle_err = _split_error(match["pa"])
        rows.append(
            SonsGeometry(
                name, float(match["waveband"]), radius, radius_err, False,
                inclination, inclination_err, is_lower, angle, angle_err,
            )
        )  # fmt: skip
    return rows


def parse_table3_text(text: str, skip: set[str] = frozenset()) -> list[SonsGeometry]:
    """Parse the R_fit column of Table 3: an 850 um radius, or an upper limit for unresolved discs.

    Targets in `skip` (those in Table 4, which has the full geometry) are left out.
    """
    rows = []
    for line in text.splitlines():
        tokens = line.split()
        # ... L*, f, lambda0, beta, T_d, R_BB, R_fit, M_dust: the last eight columns are one token each
        if len(tokens) < 9 or "\u00b1" not in tokens[-8] or "\u00b1" not in tokens[-7]:
            continue
        radius = _RADIUS.match(tokens[-2])
        if radius is None or not tokens[0][0].isalnum():
            continue
        name = _table_name(" ".join(tokens[:-8]))
        if name in skip:
            continue
        error = float(radius["error"]) if radius["error"] else None
        rows.append(
            SonsGeometry(
                name,
                850.0,
                float(radius["value"]),
                error,
                bool(radius["limit"]),
                None,
                None,
                False,
                None,
                None,
            )
        )
    return rows


def write_geometry_csv(rows: list[SonsGeometry], path: Path = DEFAULT_GEOMETRY_PATH) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(GEOMETRY_COLUMNS)
        for r in rows:
            values = [
                r.name, r.wavelength_um, r.radius_au, r.radius_err_au, int(r.radius_is_upper_limit),
                r.inclination_deg, r.inclination_err_deg, int(r.inclination_is_lower_limit),
                r.position_angle_deg, r.position_angle_err_deg,
            ]  # fmt: skip
            writer.writerow(["" if v is None else v for v in values])


def read_geometry_csv(path: Path = DEFAULT_GEOMETRY_PATH) -> list[SonsGeometry]:
    def number(text: str) -> float | None:
        return float(text) if text else None

    with path.open(newline="", encoding="utf-8") as handle:
        return [
            SonsGeometry(
                r["name"], float(r["wavelength_um"]), float(r["radius_au"]), number(r["radius_err_au"]),
                r["radius_is_upper_limit"] == "1",
                number(r["inclination_deg"]),
                number(r["inclination_err_deg"]),
                r["inclination_is_lower_limit"] == "1", number(r["position_angle_deg"]),
                number(r["position_angle_err_deg"]),
            )
            for r in csv.DictReader(handle)
        ]  # fmt: skip


def store_sons_geometry(session: Session, star: Star, rows: list[SonsGeometry]) -> None:
    """Replace the SONS mm observations of `star`. They go on a SONS disk row of their own (made primary when
    the star has no primary disk), so other surveys' disk rows are left alone. Caller commits."""
    for disk in [d for d in star.disks if d.bibcode == SONS_BIBCODE]:
        star.disks.remove(disk)
    session.flush()  # delete the old SONS disk before a new primary one is inserted
    if not rows:
        return
    disk = Disk(component="cold", method="literature", bibcode=SONS_BIBCODE)
    disk.is_primary = not any(d.is_primary for d in star.disks)
    for r in rows:
        # A limit is stored as the value itself, with no errors.
        radius_err = None if r.radius_is_upper_limit else r.radius_err_au
        inclination_err = None if r.inclination_is_lower_limit else r.inclination_err_deg
        disk.observations.append(
            DiskObservation(
                regime="mm",
                instrument="SCUBA-2",
                wavelength_um=r.wavelength_um,
                source=CATALOG_KEY,
                bibcode=SONS_BIBCODE,
                radius_au=r.radius_au,
                radius_err_lo_au=radius_err,
                radius_err_hi_au=radius_err,
                radius_is_upper_limit=r.radius_is_upper_limit,
                inclination_deg=r.inclination_deg,
                inclination_err_lo_deg=inclination_err,
                inclination_err_hi_deg=inclination_err,
                inclination_is_lower_limit=r.inclination_is_lower_limit,
                position_angle_deg=r.position_angle_deg,
                position_angle_err_lo_deg=r.position_angle_err_deg,
                position_angle_err_hi_deg=r.position_angle_err_deg,
            )
        )
    star.disks.append(disk)


@dataclass
class SonsReport:
    stored: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # target -> reason


def ingest_sons(
    session: Session,
    rows: list[SonsRow],
    geometry: list[SonsGeometry] | None = None,
    resolver: Resolver = resolve_name,
) -> SonsReport:
    """Resolve each target via SIMBAD and store its SONS photometry and geometry; failures are reported."""
    photometry_by_name = {row.name: row for row in rows}
    geometry_by_name: dict[str, list[SonsGeometry]] = {}
    for item in geometry or []:
        geometry_by_name.setdefault(item.name, []).append(item)

    report = SonsReport()
    for name in dict.fromkeys([*photometry_by_name, *geometry_by_name]):
        try:
            star = store_star(session, resolver(name), queried_name=name)
            session.flush()
            if name in photometry_by_name:
                store_sons_row(session, star, photometry_by_name[name])
            store_sons_geometry(session, star, geometry_by_name.get(name, []))
            refresh_star_orientation(star)
        except (StarNotFoundError, RuntimeError) as error:  # SimbadError is a RuntimeError
            logger.warning("SONS target %s skipped: %s", name, error)
            report.failed[name] = str(error)
            continue
        report.stored.append(name)
    session.commit()
    return report
