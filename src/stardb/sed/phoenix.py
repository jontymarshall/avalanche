"""PHOENIX stellar model grid (Husser et al. 2013, PHOENIX-ACES-AGSS-COND-2011 HiRes) from `data/phoenix/`.

The files hold surface flux F_lambda in erg/s/cm^2/cm on one shared wavelength axis (0.05 to 5.5 micron), in
folders Z-0.5, Z-0.0 and Z+0.5 (named `lte<Teff>-<logg><[M/H]>...fits`). Reading every file takes minutes, so
the spectra are binned onto a coarse log-spaced wavelength axis once and cached in `data/phoenix_grid.npz`.
The binned grid is only 2.4 MB, so a copy is committed as `config/phoenix_grid.npz` (checked against
`config/phoenix_grid.sha256`): a deployment needs none of the 3.5 GB of model files.

Beyond the last model wavelength the spectrum is continued as a Rayleigh-Jeans tail (F_nu ~ lambda^-2).
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PHOENIX_DIR = PROJECT_ROOT / "data" / "phoenix"
CACHE_PATH = PROJECT_ROOT / "data" / "phoenix_grid.npz"
SHIPPED_PATH = PROJECT_ROOT / "config" / "phoenix_grid.npz"  # the committed copy of the cache
SHIPPED_CHECKSUM_PATH = PROJECT_ROOT / "config" / "phoenix_grid.sha256"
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
    name: str = "PHOENIX-ACES"  # the model family (a BT-NextGen grid has the same layout: `btnextgen.py`)
    filled: np.ndarray | None = None  # [mh, logg, teff]: nodes that are not models but were filled in

    @staticmethod
    def _bracket(axis: np.ndarray, value: float) -> tuple[int, int, float]:
        """The two neighbouring nodes of `axis` around `value` (clamped to its range) and the weight of the
        upper one; a one-node axis gives (0, 0, 0)."""
        if len(axis) == 1:
            return 0, 0, 0.0
        value = float(np.clip(value, axis[0], axis[-1]))
        upper = int(np.clip(np.searchsorted(axis, value), 1, len(axis) - 1))
        return upper - 1, upper, (value - axis[upper - 1]) / (axis[upper] - axis[upper - 1])

    def describe(self, logg: float, mh: float) -> str:
        return f"{self.name} logg={logg:.2f} [M/H]={mh:+.2f} (interpolated between grid nodes)"

    def surface_flux_jy(
        self, wave_um: np.ndarray, teff: float, logg: float = 4.5, mh: float = 0.0
    ) -> np.ndarray:
        """Surface F_nu (Jy) at the given wavelengths for a temperature, log g and [M/H] between grid nodes.

        The log flux is interpolated linearly in Teff, log g and [M/H]; values outside the grid take its
        edge. Wavelengths past the model's end follow a Rayleigh-Jeans tail from its last bin.
        """
        t_low, t_high, t_weight = self._bracket(self.teff, teff)
        g_low, g_high, g_weight = self._bracket(self.logg, logg)
        m_low, m_high, m_weight = self._bracket(self.mh, mh)
        log_flux = 0.0
        for i_mh, w_mh in ((m_low, 1 - m_weight), (m_high, m_weight)):
            for i_logg, w_logg in ((g_low, 1 - g_weight), (g_high, g_weight)):
                spectra = self.log_flux_nu[i_mh, i_logg]
                at_teff = (1 - t_weight) * spectra[t_low] + t_weight * spectra[t_high]
                log_flux = log_flux + w_mh * w_logg * at_teff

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
    extra = {"name": np.array(grid.name)}
    if grid.filled is not None:
        extra["filled"] = grid.filled
    np.savez_compressed(
        path, teff=grid.teff, logg=grid.logg, mh=grid.mh, wave_um=grid.wave_um, log_flux_nu=grid.log_flux_nu,
        **extra,
    )  # fmt: skip


def read_cache(path: Path) -> PhoenixGrid:
    """A grid saved by `save_grid` (a file from before `name` and `filled` existed is a PHOENIX grid)."""
    data = np.load(path)
    return PhoenixGrid(
        data["teff"], data["logg"], data["mh"], data["wave_um"], data["log_flux_nu"],
        name=str(data["name"]) if "name" in data.files else "PHOENIX-ACES",
        filled=data["filled"] if "filled" in data.files else None,
    )  # fmt: skip


_read_cache = read_cache


def file_checksum(path: Path) -> str:
    """SHA-256 of a file, as hex."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_shipped_grid(path: Path = SHIPPED_PATH, checksum_path: Path = SHIPPED_CHECKSUM_PATH) -> None:
    """Raise ValueError unless the committed grid matches its recorded SHA-256 (a changed or damaged file)."""
    expected = checksum_path.read_text().split()[0]
    if file_checksum(path) != expected:
        raise ValueError(f"{path} does not match {checksum_path.name}: the grid was changed or damaged")


def grid_available(
    directory: Path = PHOENIX_DIR, cache: Path = CACHE_PATH, shipped: Path = SHIPPED_PATH
) -> bool:
    """True if `load_grid` can find a grid: a cache, the committed copy, or the model files."""
    return cache.exists() or shipped.exists() or directory.is_dir()


def load_grid(
    directory: Path = PHOENIX_DIR,
    cache: Path = CACHE_PATH,
    shipped: Path = SHIPPED_PATH,
    checksum_path: Path = SHIPPED_CHECKSUM_PATH,
) -> PhoenixGrid:
    """The binned grid: the cache if there is one, else the committed copy (checked against its SHA-256),
    else built from the model files (minutes) and cached. Raises FileNotFoundError if there is none."""
    if cache.exists():
        return _read_cache(cache)
    if shipped.exists():
        verify_shipped_grid(shipped, checksum_path)
        return _read_cache(shipped)
    if not directory.is_dir():
        raise FileNotFoundError(
            f"no PHOENIX grid: none of {cache}, {shipped} or the model files in {directory} exist"
        )
    logger.warning("building the PHOENIX cache from %s: this takes a few minutes", directory)
    grid = build_grid(directory)
    save_grid(grid, cache)
    return grid
