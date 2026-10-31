"""PHOENIX stellar model grid (Husser et al. 2013, PHOENIX-ACES-AGSS-COND-2011 HiRes) from `data/phoenix/`.

The files hold surface flux F_lambda in erg/s/cm^2/cm on one shared wavelength axis (0.05 to 5.5 micron), in
folders Z-0.5, Z-0.0 and Z+0.5 (named `lte<Teff>-<logg><[M/H]>...fits`). Reading every file takes minutes, so
the spectra are binned onto a coarse log-spaced wavelength axis once and cached in `data/phoenix_grid.npz`.

Beyond the last model wavelength the spectrum is continued as a Rayleigh-Jeans tail (F_nu ~ lambda^-2).
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PHOENIX_DIR = PROJECT_ROOT / "data" / "phoenix"
CACHE_PATH = PROJECT_ROOT / "data" / "phoenix_grid.npz"
WAVE_FILE = "WAVE_PHOENIX-ACES-AGSS-COND-2011.fits"
METALLICITY_FOLDERS = {-0.5: "Z-0.5", 0.0: "Z-0.0", 0.5: "Z+0.5"}
BIN_EDGES_UM = np.logspace(np.log10(0.05), np.log10(5.4), 1201)  # 1200 bins
LIGHT_SPEED_CM_S = 2.99792458e10
_FILE_NAME = re.compile(r"lte(\d+)-(\d\.\d\d)[+-]\d\.\d")


@dataclass
class PhoenixGrid:
    """Binned model spectra: `log_flux_nu[mh, logg, teff, wave]` is log10 of the surface F_nu in Jy.

    A surface flux times (R / d)^2 is the flux a distant observer sees.
    """

    teff: np.ndarray  # K, ascending
    logg: np.ndarray
    mh: np.ndarray
    wave_um: np.ndarray  # bin centres, ascending
    log_flux_nu: np.ndarray

    def nearest(self, logg: float, mh: float) -> tuple[int, int]:
        """Indices of the grid's logg and [M/H] closest to the requested values."""
        return int(np.argmin(abs(self.logg - logg))), int(np.argmin(abs(self.mh - mh)))

    def describe(self, logg: float, mh: float) -> str:
        i_logg, i_mh = self.nearest(logg, mh)
        return f"PHOENIX-ACES logg={self.logg[i_logg]:.1f} [M/H]={self.mh[i_mh]:+.1f}"

    def surface_flux_jy(
        self, wave_um: np.ndarray, teff: float, logg: float = 4.5, mh: float = 0.0
    ) -> np.ndarray:
        """Surface F_nu (Jy) at the given wavelengths for a temperature between the grid nodes.

        The nearest logg and [M/H] are used; the temperature is interpolated linearly in log flux.
        Wavelengths past the model's end follow a Rayleigh-Jeans tail from its last bin.
        """
        i_logg, i_mh = self.nearest(logg, mh)
        teff = float(np.clip(teff, self.teff[0], self.teff[-1]))
        upper = int(np.clip(np.searchsorted(self.teff, teff), 1, len(self.teff) - 1))
        lower = upper - 1
        weight = (teff - self.teff[lower]) / (self.teff[upper] - self.teff[lower])
        spectra = self.log_flux_nu[i_mh, i_logg]
        log_flux = (1 - weight) * spectra[lower] + weight * spectra[upper]

        wave = np.asarray(wave_um, dtype=float)
        inside = np.interp(np.log10(wave), np.log10(self.wave_um), log_flux)
        tail = log_flux[-1] - 2.0 * np.log10(wave / self.wave_um[-1])
        return 10 ** np.where(wave > self.wave_um[-1], tail, inside)


def _read_wavelength_um(directory: Path) -> np.ndarray:
    from astropy.io import fits

    return fits.getdata(directory / WAVE_FILE).astype(float) * 1e-4  # Angstrom -> micron


def build_grid(directory: Path = PHOENIX_DIR) -> PhoenixGrid:
    """Read every model file under `directory` and bin it. Slow (minutes): see `load_grid`."""
    from astropy.io import fits

    wave_um = _read_wavelength_um(directory)
    edges = BIN_EDGES_UM
    centres = np.sqrt(edges[:-1] * edges[1:])
    counts, _ = np.histogram(wave_um, bins=edges)
    mh_values = sorted(METALLICITY_FOLDERS)
    found: dict[tuple[int, float, float], Path] = {}
    for mh, folder in METALLICITY_FOLDERS.items():
        for path in (directory / folder).glob("lte*.fits"):
            match = _FILE_NAME.match(path.name)
            if match:
                found[(int(match[1]), float(match[2]), mh)] = path
    if not found:
        raise FileNotFoundError(f"no PHOENIX model files under {directory}")

    teffs = sorted({key[0] for key in found})
    loggs = sorted({key[1] for key in found})
    grid = np.full((len(mh_values), len(loggs), len(teffs), len(centres)), np.nan, dtype=np.float32)
    for (teff, logg, mh), path in found.items():
        flux_lambda = fits.getdata(path).astype(float)  # erg/s/cm^2/cm
        binned = np.histogram(wave_um, bins=edges, weights=flux_lambda)[0] / np.maximum(counts, 1)
        flux_nu_jy = binned * (centres * 1e-4) ** 2 / LIGHT_SPEED_CM_S * 1e23  # erg/s/cm^2/Hz -> Jy
        grid[mh_values.index(mh), loggs.index(logg), teffs.index(teff)] = np.log10(
            np.maximum(flux_nu_jy, 1e-30)
        )
        logger.info("binned %s", path.name)
    return PhoenixGrid(np.array(teffs, float), np.array(loggs), np.array(mh_values), centres, grid)


def save_grid(grid: PhoenixGrid, path: Path = CACHE_PATH) -> None:
    np.savez_compressed(
        path, teff=grid.teff, logg=grid.logg, mh=grid.mh, wave_um=grid.wave_um, log_flux_nu=grid.log_flux_nu
    )


def load_grid(directory: Path = PHOENIX_DIR, cache: Path = CACHE_PATH) -> PhoenixGrid:
    """The binned grid, built from the model files on first use and cached afterwards."""
    if cache.exists():
        data = np.load(cache)
        return PhoenixGrid(data["teff"], data["logg"], data["mh"], data["wave_um"], data["log_flux_nu"])
    logger.warning("building the PHOENIX cache from %s: this takes a few minutes", directory)
    grid = build_grid(directory)
    save_grid(grid, cache)
    return grid
