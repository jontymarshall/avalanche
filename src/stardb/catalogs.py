"""Load and validate `config/catalogs.yaml`."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, model_validator

DEFAULT_CATALOGS_PATH = Path(__file__).resolve().parents[2] / "config" / "catalogs.yaml"


class ColumnMapping(BaseModel):
    """How one VizieR column maps into stardb."""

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
    flux_unit: Literal["Jy", "mJy"] = "Jy"  # unit of a flux column (not used for magnitudes)
    # Named conversion applied to the raw values before the flux conversion (implemented in ingest),
    # e.g. "tycho2_to_johnson".
    transform: str | None = None
    # Drop the point when flux or error is <= 0 (some catalogs store non-detections that way)
    require_positive: bool = False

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
    key: str
    name: str
    vizier_id: str
    bibcode: str
    match_radius_arcsec: float
    verified: bool = False
    columns: list[ColumnMapping] = []


def load_catalogs(path: Path = DEFAULT_CATALOGS_PATH) -> list[Catalog]:
    """Read the catalog config. Raises if any entry is invalid or keys are duplicated."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    catalogs = [Catalog.model_validate(entry) for entry in raw["catalogs"]]
    keys = [c.key for c in catalogs]
    duplicates = {k for k in keys if keys.count(k) > 1}
    if duplicates:
        raise ValueError(f"duplicate catalog keys: {sorted(duplicates)}")
    return catalogs
