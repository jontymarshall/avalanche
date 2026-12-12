"""Stellar mass and age from MIST isochrones (MIST v1.2, vvcrit 0.4, [Fe/H] -4 to +0.5).

The star's fitted effective temperature and luminosity are compared with every point of the isochrones of the
nearest [Fe/H] in `config/mist_grid.npz` (built by `scripts/build_mist_grid.py`, checked against its SHA-256).
Each point gets a Gaussian likelihood in log Teff and log L and a prior weight: the length of the point's
mass interval along its isochrone, a Salpeter initial mass function (dN/dm ~ m^-2.35) and a flat prior in age
(the grid is 0.1 dex apart, so each age counts in proportion to its value). The mass and age are the weighted
median and 16th / 84th percentiles of that posterior. The result is `None` for a star far from every isochrone
(a white dwarf, a giant past the phases kept).

The age of a main-sequence star is poorly constrained by Teff and L alone, so the posterior is wide; read
the errors. The [Fe/H] of the fit is prior-dominated, so the nearest grid value is used.
"""

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from avalanchedb.sed.stellar import Quantity

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SHIPPED_PATH = PROJECT_ROOT / "config" / "mist_grid.npz"
SHIPPED_CHECKSUM_PATH = PROJECT_ROOT / "config" / "mist_grid.sha256"

MIN_LOG_TEFF_ERROR = 0.01  # dex: model systematics dominate the fitted errors of bright stars
MIN_LOG_L_ERROR = 0.03
MAX_CHI2 = 25.0  # the best isochrone point must lie within 5 sigma, else the star is off the grid
SALPETER_SLOPE = -2.35


@dataclass
class MistGrid:
    """The isochrone points of every [Fe/H], flat, with the prior weight of each point."""

    feh: np.ndarray  # the [Fe/H] of each isochrone set
    sets: list[dict[str, np.ndarray]]  # per [Fe/H]: log_age, mass, log_L, log_Teff, prior


@dataclass
class MistResult:
    mass: Quantity  # M_sun, current mass
    age_myr: Quantity
    feh_used: float
    chi2_min: float


def verify_shipped_grid(path: Path = SHIPPED_PATH, checksum_path: Path = SHIPPED_CHECKSUM_PATH) -> None:
    """Raise if the committed grid does not match its recorded SHA-256."""
    expected = checksum_path.read_text().split()[0]
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(
            f"{path} does not match {checksum_path.name}; rebuild it with scripts/build_mist_grid.py"
        )


def _prior_weights(log_age: np.ndarray, initial_mass: np.ndarray) -> np.ndarray:
    """Mass-interval x IMF x age weight of each point; points are ordered by age, then along the isochrone."""
    weight = np.zeros(len(log_age))
    start = 0
    while start < len(log_age):
        stop = start
        while stop < len(log_age) and log_age[stop] == log_age[start]:
            stop += 1
        mass = initial_mass[start:stop]
        if len(mass) > 1:
            interval = np.abs(np.gradient(mass))
            weight[start:stop] = interval * mass**SALPETER_SLOPE
        start = stop
    return weight * 10.0**log_age  # flat in age: the grid is even in log age


def grid_from_arrays(feh: np.ndarray, lengths: np.ndarray, rows: np.ndarray) -> MistGrid:
    """Split the flat table of `config/mist_grid.npz` into one set per [Fe/H] and add the prior weights."""
    sets = []
    for edge, length in zip(np.concatenate([[0], np.cumsum(lengths)[:-1]]), lengths, strict=True):
        block = rows[edge : edge + length].astype(float)
        sets.append(
            {
                "log_age": block[:, 0],
                "mass": block[:, 2],
                "log_L": block[:, 3],
                "log_Teff": block[:, 4],
                "prior": _prior_weights(block[:, 0], block[:, 1]),
            }
        )
    return MistGrid(np.asarray(feh, dtype=float), sets)


@lru_cache(maxsize=1)
def load_grid(path: Path = SHIPPED_PATH) -> MistGrid:
    """The committed MIST grid, checked against its checksum (the default path only)."""
    if path == SHIPPED_PATH:
        verify_shipped_grid()
    with np.load(path) as data:
        return grid_from_arrays(data["feh"], data["lengths"], data["rows"])


def grid_available() -> bool:
    return SHIPPED_PATH.exists() and SHIPPED_CHECKSUM_PATH.exists()


def weighted_percentiles(
    values: np.ndarray, weights: np.ndarray, percentiles: tuple[float, ...]
) -> list[float]:
    """Percentiles of a weighted sample, interpolating between the sorted values."""
    order = np.argsort(values)
    values, weights = values[order], weights[order]
    cumulative = (np.cumsum(weights) - 0.5 * weights) / weights.sum()
    return [float(np.interp(p / 100.0, cumulative, values)) for p in percentiles]


def _log_error(quantity: Quantity, floor: float) -> float:
    """The mean 1-sigma error of a positive quantity in dex (never below `floor`)."""
    errors = [e for e in (quantity.err_lo, quantity.err_hi) if e is not None]
    relative = np.mean(errors) / quantity.value / np.log(10.0) if errors else 0.0
    return float(max(relative, floor))


def isochrone_mass_and_age(
    teff: Quantity, luminosity: Quantity, feh: float | None = None, grid: MistGrid | None = None
) -> MistResult | None:
    """Mass and age of a star from its Teff (K) and luminosity (L_sun), or None when no isochrone is close."""
    grid = grid or load_grid()
    node = int(np.argmin(np.abs(grid.feh - (0.0 if feh is None else feh))))
    points = grid.sets[node]
    log_t, log_l = np.log10(teff.value), np.log10(luminosity.value)
    chi2 = ((points["log_Teff"] - log_t) / _log_error(teff, MIN_LOG_TEFF_ERROR)) ** 2 + (
        (points["log_L"] - log_l) / _log_error(luminosity, MIN_LOG_L_ERROR)
    ) ** 2
    if chi2.min() > MAX_CHI2:
        return None
    weight = np.exp(-0.5 * (chi2 - chi2.min())) * points["prior"]
    if weight.sum() <= 0:
        return None
    mass = weighted_percentiles(points["mass"], weight, (16, 50, 84))
    age = weighted_percentiles(10.0 ** (points["log_age"] - 6.0), weight, (16, 50, 84))
    return MistResult(
        Quantity(mass[1], mass[1] - mass[0], mass[2] - mass[1]),
        Quantity(age[1], age[1] - age[0], age[2] - age[1]),
        float(grid.feh[node]),
        float(chi2.min()),
    )
