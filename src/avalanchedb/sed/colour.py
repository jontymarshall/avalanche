"""Colour corrections for the wide bands of WISE, AKARI, Spitzer, IRAS and Herschel photometry.

A catalog flux density is quoted for a reference spectrum (for example Fnu proportional to 1/nu for IRAS, PACS
and SPIRE, 1/nu^2 for WISE). A source with another spectrum, such as a star with a cold disk, has a true flux
density at the band's reference wavelength that differs by a few to tens of percent, and by much more for cold
sources in short bands.

The tables are in `config/colour_corrections.yaml`, with their sources and how each is applied (divide or
multiply). Fluxes taken from papers are assumed to be colour corrected already and catalog fluxes are not;
the YAML lists exceptions. This module turns them into one number per band: `correction_for_band` returns
the factor to DIVIDE a flux by. The factor depends on the source's own spectrum, so it is applied after a
first fit: `local_index` reads the slope of the fitted model at the band, and `avalanchedb.sed.fit` fits again
with the corrected fluxes.

Tables are of two kinds. Power-law tables are indexed by the slope directly. Black-body tables are indexed by
temperature; the slope is converted to the temperature whose black body has that slope at the band's reference
wavelength. When a band has both, the black-body table is used where the slope lies inside its range (cold
dust) and the power-law table beyond it (photospheres, which are Rayleigh-Jeans). Slopes outside every table
are clamped to its nearest entry.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import numpy as np
import yaml

from avalanchedb.catalogs import DEFAULT_CATALOGS_PATH

DEFAULT_COLOUR_PATH = DEFAULT_CATALOGS_PATH.parent / "colour_corrections.yaml"
HC_OVER_K_UM_K = 14387.77  # h c / k in micron kelvin
SLOPE_STEP = 0.1  # the slope is measured between wavelengths 10% either side of the band


@dataclass(frozen=True)
class Instrument:
    """The correction tables of one instrument."""

    apply: str  # "divide" or "multiply"
    power_law_index: np.ndarray | None = None  # ascending
    power_law: dict[str, np.ndarray] = field(default_factory=dict)
    temperature_k: np.ndarray | None = None  # ascending
    blackbody: dict[str, np.ndarray] = field(default_factory=dict)  # NaN where the table has no entry
    reference_um: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceRules:
    """Which sources of photometry are assumed to be colour corrected already."""

    papers_corrected: bool = True
    catalogs_corrected: bool = False
    paper_key_prefix: str = "paper_"
    paper_keys: tuple[str, ...] = ()
    overrides: dict[str, bool] = field(default_factory=dict)  # source key -> already corrected

    def is_paper(self, source: str | None) -> bool:
        """True if `source` (a catalog or paper key) holds values taken from a paper."""
        return source is not None and (source.startswith(self.paper_key_prefix) or source in self.paper_keys)

    def already_corrected(self, source: str | None) -> bool:
        """True if the fluxes filed under `source` include the correction."""
        if source in self.overrides:
            return self.overrides[source]
        return self.papers_corrected if self.is_paper(source) else self.catalogs_corrected


@dataclass(frozen=True)
class ColourTables:
    instruments: dict[str, Instrument]
    instrument_of_band: dict[str, str]
    sources: SourceRules = field(default_factory=SourceRules)


def _array(values: list[float | None], order: np.ndarray) -> np.ndarray:
    return np.array([np.nan if v is None else v for v in values], dtype=float)[order]


@cache
def load_tables(path: Path = DEFAULT_COLOUR_PATH) -> ColourTables:
    """Read the correction tables (cached)."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw = document["instruments"]
    rules = document.get("sources", {})
    sources = SourceRules(
        papers_corrected=rules.get("papers", "corrected") == "corrected",
        catalogs_corrected=rules.get("catalogs", "uncorrected") == "corrected",
        paper_key_prefix=rules.get("paper_key_prefix", "paper_"),
        paper_keys=tuple(rules.get("paper_keys", [])),
        overrides={key: value == "corrected" for key, value in rules.get("overrides", {}).items()},
    )
    instruments: dict[str, Instrument] = {}
    owner: dict[str, str] = {}
    for key, entry in raw.items():
        kwargs: dict[str, object] = {"apply": entry["apply"], "reference_um": entry.get("reference_um", {})}
        bands: list[str] = []
        if "power_law" in entry:
            order = np.argsort(entry["power_law"]["index"])
            kwargs["power_law_index"] = np.array(entry["power_law"]["index"], dtype=float)[order]
            kwargs["power_law"] = {b: _array(v, order) for b, v in entry["power_law"]["values"].items()}
            bands += list(entry["power_law"]["values"])
        if "blackbody" in entry:
            order = np.argsort(entry["blackbody"]["temperature_k"])
            kwargs["temperature_k"] = np.array(entry["blackbody"]["temperature_k"], dtype=float)[order]
            kwargs["blackbody"] = {b: _array(v, order) for b, v in entry["blackbody"]["values"].items()}
            bands += list(entry["blackbody"]["values"])
        instruments[key] = Instrument(**kwargs)  # type: ignore[arg-type]
        owner.update({band: key for band in bands})
    return ColourTables(instruments, owner, sources)


# photometry band names that have a table; the fit only looks at these
CORRECTED_BANDS = frozenset(load_tables().instrument_of_band)


def blackbody_index(wave_um: float, temperature_k: np.ndarray) -> np.ndarray:
    """Slope d ln F_nu / d ln nu of a black body at `wave_um`: 2 for Rayleigh-Jeans, negative in Wien."""
    x = HC_OVER_K_UM_K / (wave_um * np.asarray(temperature_k, dtype=float))
    return 3.0 - x / -np.expm1(-x)


def local_index(wave_um: float, flux_at: Callable[[np.ndarray], np.ndarray]) -> float:
    """Slope d ln F_nu / d ln nu of a model spectrum at `wave_um`."""
    edges = np.array([wave_um * (1.0 - SLOPE_STEP), wave_um * (1.0 + SLOPE_STEP)])
    flux = np.asarray(flux_at(edges), dtype=float)
    if np.any(flux <= 0) or not np.all(np.isfinite(flux)):
        return 2.0  # no usable model: assume the Rayleigh-Jeans slope of a star
    return float(-np.log(flux[1] / flux[0]) / np.log(edges[1] / edges[0]))


def _blackbody_value(instrument: Instrument, band: str, index: float) -> tuple[float, bool]:
    """(table value, whether `index` lies inside the black-body slope range of the table)."""
    values = instrument.blackbody[band]
    known = np.isfinite(values)
    slope = blackbody_index(instrument.reference_um[band], instrument.temperature_k[known])  # type: ignore[index]
    inside = bool(slope[0] <= index <= slope[-1])
    return float(np.interp(index, slope, values[known])), inside  # slope rises with temperature


def correction_for_band(
    band: str, index: float, tables: ColourTables | None = None, catalog: str | None = None
) -> float:
    """The factor to divide a catalog flux of `band` by, for a source with spectral slope `index`.

    Returns 1.0 for a band without a table, and for a `catalog` (the source key of the flux) whose fluxes are
    assumed to be corrected already: papers by default, catalogs not (see `SourceRules`).
    """
    tables = tables or load_tables()
    key = tables.instrument_of_band.get(band)
    if key is None:
        return 1.0
    instrument = tables.instruments[key]
    if tables.sources.already_corrected(catalog):
        return 1.0
    value = None
    if band in instrument.blackbody:
        value, inside = _blackbody_value(instrument, band, index)
        if not inside and band in instrument.power_law:
            value = None
    if value is None:
        value = float(np.interp(index, instrument.power_law_index, instrument.power_law[band]))
    return value if instrument.apply == "divide" else 1.0 / value
