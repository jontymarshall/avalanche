"""Ingest the ALMA REASONS survey results from a local pandas DataFrame (one row per target).

REASONS is not a VizieR catalog, so it has no entry in config/catalogs.yaml. The columns map as follows:

    Fbelt, Fstar        ALMA flux of the belt / the star at `wavelength` -> `photometry`
    R, width, inc, PA   resolved geometry                               -> primary `disks` row
    f, rbb, Tcold       fractional luminosity, blackbody radius, dust T  -> primary `disks` row
    Massmm              mm dust mass                                     -> primary `disks` row
    Lstar, Rstar, Tstar fitted stellar parameters (only if still empty)  -> `stars`
    d, Age              distance, age                                    -> `measurements`
    *_1sigdwn/_1sigup   asymmetric errors (the file stores the lower error as a negative number)

Units are not recorded in the file; the ones assumed here (UNITS below) follow the values' typical ranges.
Not stored: Sigmatot, fracwidth, group flags, and inclinations that are lower limits.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from stardb.ingest.pipeline import store_star
from stardb.ingest.simbad import SimbadStar, StarNotFoundError, resolve_name
from stardb.models import CatalogFetch, Disk, Measurement, Photometry, Star

logger = logging.getLogger(__name__)

CATALOG_KEY = "reasons"
# Also how re-ingestion finds the disk it created earlier.
REASONS_BIBCODE = "2025A&A...693A.151M"  # Matra et al. 2025

# Units of the file's columns (not stated in it; confirmed from Table 1 of arXiv:2501.09058).
UNITS = {
    "wavelength": "mm",
    "Fbelt": "mJy",
    "Fstar": "uJy",
    "R": "au",
    "width": "au",
    "rbb": "au",
    "Massmm": "Mearth",
    "Age": "Myr",
}

Resolver = Callable[[str], SimbadStar]


def read_reasons(path: str | Path) -> pd.DataFrame:
    """Load the pickled DataFrame. Only open files you trust: unpickling can run code."""
    return pd.read_pickle(path)


def simbad_name(target: str) -> str:
    """REASONS target label -> a name SIMBAD understands: "HD105" -> "HD 105", "TWA7" -> "TWA 7"."""
    match = re.fullmatch(r"([A-Za-z]+)(\d.*)", target.strip())
    return f"{match.group(1)} {match.group(2)}" if match else target.strip()


def _value(row: pd.Series, column: str) -> float | None:
    value = row.get(column)
    return None if value is None or pd.isna(value) else float(value)


def _errors(row: pd.Series, column: str) -> tuple[float | None, float | None]:
    """(lower, upper) 1-sigma errors as positive numbers, or None where missing."""
    lower, upper = _value(row, f"{column}_1sigdwn"), _value(row, f"{column}_1sigup")
    return (None if lower is None else abs(lower)), (None if upper is None else abs(upper))


def _mean_error(row: pd.Series, column: str) -> float | None:
    errors = [e for e in _errors(row, column) if e is not None]
    return float(np.mean(errors)) if errors else None


def _flag(row: pd.Series, column: str) -> str | None:
    value = row.get(column)
    return None if value is None or pd.isna(value) else str(value)


def _disk_from_row(row: pd.Series) -> Disk:
    disk = Disk(component="cold", method="literature", bibcode=REASONS_BIBCODE)
    for column, field_name in [
        ("f", "fractional_luminosity"),
        ("Tcold", "dust_temperature"),
        ("rbb", "blackbody_radius"),
        ("Massmm", "dust_mass"),
        ("R", "radius"),
        ("width", "width"),
        ("h", "aspect_ratio"),
        ("inc", "inclination"),
    ]:
        unit = {
            "Tcold": "_k",
            "rbb": "_au",
            "Massmm": "_mearth",
            "R": "_au",
            "width": "_au",
            "inc": "_deg",
        }.get(column, "")
        lo, hi = _errors(row, column)
        setattr(disk, f"{field_name}{unit}", _value(row, column))
        # attribute order in models.py: <name>_err_lo<unit>
        setattr(disk, f"{field_name}_err_lo{unit}", lo)
        setattr(disk, f"{field_name}_err_hi{unit}", hi)
    # A limit is stored as the value itself, flagged, with no errors.
    disk.width_is_upper_limit = _flag(row, "width_lims") == "u"
    if disk.width_is_upper_limit:
        disk.width_err_lo_au = disk.width_err_hi_au = None
    disk.aspect_ratio_is_upper_limit = _flag(row, "h_lims") == "u"
    if disk.aspect_ratio_is_upper_limit:
        disk.aspect_ratio_err_lo = disk.aspect_ratio_err_hi = None
    inclination_limit = _flag(row, "inc_lims")
    disk.inclination_is_upper_limit = inclination_limit == "u"
    if disk.inclination_is_upper_limit:
        disk.inclination_err_lo_deg = disk.inclination_err_hi_deg = None
    elif inclination_limit == "l":  # lower limits have no column: leave the inclination empty
        disk.inclination_deg = disk.inclination_err_lo_deg = disk.inclination_err_hi_deg = None
    disk.position_angle_deg = _value(row, "PA")
    return disk


def store_reasons_row(session: Session, star: Star, row: pd.Series) -> None:
    """Replace everything REASONS contributed for `star` with the values in `row`. Caller commits."""
    old_fetch = session.scalars(
        select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == CATALOG_KEY)
    ).first()
    if old_fetch is not None:
        session.delete(old_fetch)  # cascades to its measurements and photometry
    for disk in [d for d in star.disks if d.bibcode == REASONS_BIBCODE]:
        star.disks.remove(disk)
    session.flush()

    fetch = CatalogFetch(star=star, catalog=CATALOG_KEY, status="matched", source_id=str(row["Target"]))
    session.add(fetch)

    wavelength_mm = float(row["wavelength"])
    wavelength_um = wavelength_mm * 1000.0
    for column, label, scale in [("Fbelt", "ALMA", 1e-3), ("Fstar", "ALMA.star", 1e-6)]:
        flux = _value(row, column)
        if flux is None:
            continue
        error = _mean_error(row, column)
        star.photometry.append(
            Photometry(
                fetch=fetch,
                band=f"{label}.{wavelength_mm:g}mm",
                wavelength_um=wavelength_um,
                flux_jy=flux * scale,
                flux_err_jy=None if error is None else error * scale,
                is_upper_limit=_flag(row, f"{column}_lims") == "u",
                catalog=CATALOG_KEY,
                bibcode=REASONS_BIBCODE,
            )
        )

    for column, parameter, unit in [("d", "distance_reasons", "pc"), ("Age", "age", UNITS["Age"])]:
        value = _value(row, column)
        if value is not None:
            star.measurements.append(
                Measurement(
                    fetch=fetch,
                    parameter=parameter,
                    value=value,
                    error=_mean_error(row, column),
                    unit=unit,
                    catalog=CATALOG_KEY,
                    bibcode=REASONS_BIBCODE,
                )
            )

    for column, name in [("Lstar", "lstar"), ("Rstar", "rstar"), ("Tstar", "tstar")]:
        if getattr(star, name) is None and (value := _value(row, column)) is not None:
            lo, hi = _errors(row, column)
            setattr(star, name, value)
            setattr(star, f"{name}_err_lo", lo)
            setattr(star, f"{name}_err_hi", hi)

    disk = _disk_from_row(row)
    disk.is_primary = not any(d.is_primary for d in star.disks)
    star.disks.append(disk)


@dataclass
class ReasonsReport:
    stored: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # target -> reason


def ingest_reasons(session: Session, frame: pd.DataFrame, resolver: Resolver = resolve_name) -> ReasonsReport:
    """Resolve each target via SIMBAD and store its REASONS values. Failed targets are reported, not fatal."""
    report = ReasonsReport()
    for _, row in frame.iterrows():
        target = str(row["Target"])
        name = simbad_name(target)
        try:
            star = store_star(session, resolver(name), queried_name=name)
            session.flush()
            store_reasons_row(session, star, row)
        except (StarNotFoundError, RuntimeError) as error:  # SimbadError is a RuntimeError
            logger.warning("REASONS target %s skipped: %s", target, error)
            report.failed[target] = str(error)
            continue
        report.stored.append(target)
    session.commit()
    return report
