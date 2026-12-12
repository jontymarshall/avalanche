"""Load and validate `config/catalogs.yaml`."""

import csv
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, model_validator

DEFAULT_CATALOGS_PATH = Path(__file__).resolve().parents[2] / "config" / "catalogs.yaml"

SPEED_OF_LIGHT = 2.99792458e8  # m/s

FluxUnit = Literal["Jy", "mJy", "uJy", "cW/m2/nm"]
# Multiplier to Jy for units that do not depend on wavelength.
FLUX_UNIT_TO_JY = {"Jy": 1.0, "mJy": 1e-3, "uJy": 1e-6}


def flux_to_jy(value: float, unit: FluxUnit, wavelength_um: float) -> float:
    """Convert a flux density to Jy. "cW/m2/nm" (TD-1) is 1e-2 W/m^2/nm, a per-wavelength unit, so it needs
    the wavelength: F_nu = F_lambda * lambda^2 / c."""
    if unit == "cW/m2/nm":
        f_lambda = value * 1e-2 * 1e9  # W / m^2 / m
        wavelength_m = wavelength_um * 1e-6
        return f_lambda * wavelength_m**2 / SPEED_OF_LIGHT * 1e26
    return value * FLUX_UNIT_TO_JY[unit]


class ColumnMapping(BaseModel):
    """How one VizieR column maps into avalanchedb."""

    column: str
    kind: Literal["measurement", "photometry"]
    error_column: str | None = None
    # measurement fields
    parameter: str | None = None
    unit: str | None = None
    # photometry fields
    band: str | None = None
    wavelength_um: float | None = None
    zero_point_jy: float | None = None  # set => column is a magnitude, convert to Jy
    flux_unit: FluxUnit = "Jy"  # unit of a flux column (not used for magnitudes)
    # Column holding a limit flag per row ("<" = the value is an upper limit), e.g. in JCMT/SONS tables
    limit_column: str | None = None
    # Named conversion applied to the raw values before the flux conversion (implemented in ingest),
    # e.g. "tycho2_to_johnson".
    transform: str | None = None
    # The column is a colour X - Y and this names the column holding magnitude Y: the magnitude is their sum
    relative_to: str | None = None
    error_scale: float = 1.0  # multiplies the error column, e.g. 0.01 for an error given in 0.01 mag
    min_error: float | None = None  # magnitude error used when the catalog has none, and its floor
    # Drop the point when flux or error is <= 0 (some catalogs store non-detections that way)
    require_positive: bool = False
    # Compilations only. The paper this one column was taken from, if not the catalog's own bibcode.
    bibcode: str | None = None
    # Column naming each row's source paper; the name is looked up in the catalog's `references_file`
    reference_column: str | None = None
    # A value with no error given is an upper limit (and a value of zero or less is no value at all)
    no_error_is_limit: bool = False

    @model_validator(mode="after")
    def check_required_fields(self) -> "ColumnMapping":
        if self.zero_point_jy is not None and self.flux_unit != "Jy":
            raise ValueError(f"column {self.column!r} is a magnitude; flux_unit does not apply")
        if self.kind == "measurement" and not self.parameter:
            raise ValueError(f"measurement column {self.column!r} needs a 'parameter'")
        if self.kind == "photometry" and (not self.band or self.wavelength_um is None):
            raise ValueError(f"photometry column {self.column!r} needs 'band' and 'wavelength_um'")
        return self


class Catalog(BaseModel):
    """One catalog and how to read it.

    Most catalogs come from VizieR (`vizier_id`). A catalog with `service: tap` is queried by ADQL from a TAP
    service instead (used for Gaia DR3, which VizieR mirrors here cannot serve): `vizier_id` then holds the
    catalog's name, `tap_table` the table, and `column` names are that service's column names.
    """

    key: str
    name: str
    vizier_id: str
    bibcode: str
    match_radius_arcsec: float
    verified: bool = False
    columns: list[ColumnMapping] = []
    id_column: str | None = (
        None  # column holding the source's own identifier, stored as the fetch's source_id
    )
    service: Literal["vizier", "tap"] = "vizier"
    tap_url: str | None = None
    tap_table: str | None = None
    # Extra ADQL select expressions, e.g. "1.0857362/phot_g_mean_flux_over_error AS e_phot_g_mag"
    tap_select: list[str] = []
    # Approximate epoch (decimal year) of the catalog positions; none means J2000. VizieR catalogs: the
    # search position is moved to this epoch with the star's proper motion. TAP catalogs: each candidate is
    # moved back to J2000 with its own proper motion before matching. Either way fast movers still match.
    epoch: float | None = None
    # How far (years) an observation can be from `epoch` (a survey takes years): the match radius of a VizieR
    # search grows by the star's proper motion over this time, which only matters for fast movers.
    epoch_uncertainty_yr: float = 0.0
    # CSV (columns Ref, BibCode) in config/catalog_references/ that turns the names in a `reference_column`
    # into bibcodes
    references_file: str | None = None

    @model_validator(mode="after")
    def check_tap_fields(self) -> "Catalog":
        if self.service == "tap" and not (self.tap_url and self.tap_table):
            raise ValueError(f"catalog {self.key!r} uses service 'tap' and needs 'tap_url' and 'tap_table'")
        return self


@cache
def load_references(file_name: str) -> dict[str, str]:
    """Reference name -> bibcode, from a catalog's `references_file`."""
    path = DEFAULT_CATALOGS_PATH.parent / "catalog_references" / file_name
    with path.open(encoding="utf-8", newline="") as handle:
        return {row["Ref"]: row["BibCode"] for row in csv.DictReader(handle)}


def load_catalogs(path: Path = DEFAULT_CATALOGS_PATH) -> list[Catalog]:
    """Read the catalog config. Raises if any entry is invalid or keys are duplicated."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    catalogs = [Catalog.model_validate(entry) for entry in raw["catalogs"]]
    keys = [c.key for c in catalogs]
    duplicates = {k for k in keys if keys.count(k) > 1}
    if duplicates:
        raise ValueError(f"duplicate catalog keys: {sorted(duplicates)}")
    return catalogs
