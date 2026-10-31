"""Colour corrections for WISE and AKARI mid-infrared fluxes.

A catalog flux density is quoted for a reference spectrum (WISE: F_nu proportional to nu^-2; AKARI: F_nu
proportional to nu). The flux of a source with a different spectrum, such as a star with a cold disk, differs
by a few to tens of percent in the wide mid-infrared bands:

    true flux density = quoted flux density / correction

The tables are in `config/colour_corrections.yaml` with their sources. The correction depends on the source's
own spectrum, so it is applied after a first fit: `local_index` reads the spectral slope of the fitted model
at the band, and `correction_for_band` turns the slope into a factor (`stardb.sed.fit` repeats the fit with
the corrected fluxes).

WISE gives the factor for power-law spectra, which the slope selects directly. AKARI gives it for black
bodies; the slope is converted to the black-body temperature with the same slope at the band's
reference wavelength.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np
import yaml

from stardb.catalogs import DEFAULT_CATALOGS_PATH

DEFAULT_COLOUR_PATH = DEFAULT_CATALOGS_PATH.parent / "colour_corrections.yaml"
HC_OVER_K_UM_K = 14387.77  # h c / k in micron kelvin

# photometry band name -> (table, column of that table)
CORRECTED_BANDS = {
    "WISE.W1": ("wise", "W1"),
    "WISE.W2": ("wise", "W2"),
    "WISE.W3": ("wise", "W3"),
    "WISE.W4": ("wise", "W4"),
    "AKARI.S9W": ("akari", "S9W"),
    "AKARI.L18W": ("akari", "L18W"),
}
SLOPE_STEP = 0.1  # the slope is measured between wavelengths 10% either side of the band


@dataclass(frozen=True)
class ColourTables:
    wise_index: np.ndarray  # power-law index, ascending
    wise: dict[str, np.ndarray]
    akari_temperature_k: np.ndarray  # ascending
    akari_reference_um: dict[str, float]
    akari: dict[str, np.ndarray]  # NaN where the table has no entry


@cache
def load_tables(path: Path = DEFAULT_COLOUR_PATH) -> ColourTables:
    """Read the correction tables (cached)."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    order = np.argsort(raw["wise"]["power_law_index"])
    wise_index = np.array(raw["wise"]["power_law_index"], dtype=float)[order]
    wise = {band: np.array(values, dtype=float)[order] for band, values in raw["wise"]["bands"].items()}
    akari = {
        band: np.array([np.nan if v is None else v for v in values], dtype=float)
        for band, values in raw["akari"]["bands"].items()
    }
    return ColourTables(
        wise_index,
        wise,
        np.array(raw["akari"]["temperature_k"], dtype=float),
        {band: float(w) for band, w in raw["akari"]["reference_wavelength_um"].items()},
        akari,
    )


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


def correction_for_band(band: str, index: float, tables: ColourTables | None = None) -> float:
    """The factor to divide a catalog flux of `band` by, for a source with spectral slope `index`.

    Returns 1.0 for a band without a table. Slopes outside the tables are clamped to the nearest entry.
    """
    if band not in CORRECTED_BANDS:
        return 1.0
    tables = tables or load_tables()
    kind, column = CORRECTED_BANDS[band]
    if kind == "wise":
        return float(np.interp(index, tables.wise_index, tables.wise[column]))
    values = tables.akari[column]
    known = np.isfinite(values)
    slope = blackbody_index(tables.akari_reference_um[column], tables.akari_temperature_k[known])
    return float(np.interp(index, slope, values[known]))  # slope rises with temperature
