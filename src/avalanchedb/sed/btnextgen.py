"""BT-NextGen stellar model grid (Allard et al., AGSS2009 abundances), a replacement for PHOENIX-ACES.

The files (`lte<Teff/100>-<logg><[M/H]>a<[alpha/M]>.BT-NextGen.7.dat.txt`, from the SVO theoretical spectra
server) hold two columns: wavelength in Angstrom and the surface flux F_lambda in erg/s/cm^2/Angstrom, from
0 to 1000 micron on an irregular axis (about 400,000 rows a file). They cover Teff 3000-30000 K (100 K steps
to 7000 K, 200 K to 12000 K, 500 K to 20000 K, then 1000 K), log g 3.0-5.0 in 0.5 steps and [M/H] -0.5 to
+0.5.

The grid built here has the same layout as the PHOENIX one (`PhoenixGrid`): [M/H] -0.5, 0.0, +0.5 by log g
by Teff by wavelength, binned onto a log-spaced axis of 0.05-1000 micron (the same 0.4% steps) as log10 F_nu
in Jy. A bin is the mean of F_lambda over its samples weighted by their spacing. Choices:

* alpha: the files have [alpha/M] 0.0 for [M/H] 0.0 and +0.5, but only +0.2 is complete for [M/H] -0.5 (the
  usual alpha enhancement of metal-poor stars), so that is the one used for -0.5.
* the models at log g 5.0 stop at 10000 K: the missing nodes (Teff 10200-30000 K) are extrapolated linearly
  in log g from 4.0 and 4.5 and listed in `PhoenixGrid.filled`, so fits there are model-dependent.
* wavelengths past 1000 micron follow a Rayleigh-Jeans tail (`PhoenixGrid.surface_flux_jy`), as before.

`build_grid` reads the files straight from the .tgz (about 5 GB, 2075 models; about 15 minutes) or from a
folder of extracted files; the binned grid is only a few MB, so a copy is committed as
`config/btnextgen_grid.npz` (SHA-256 in `config/btnextgen_grid.sha256`) and a deployment needs none of the
model files."""

import io
import logging
import re
import tarfile
from pathlib import Path

import numpy as np

from avalanchedb.sed.phoenix import (
    LIGHT_SPEED_CM_S,
    PROJECT_ROOT,
    PhoenixGrid,
    file_checksum,
    read_cache,
    save_grid,
)

logger = logging.getLogger(__name__)

NAME = "BT-NextGen"
SOURCE_DIR = PROJECT_ROOT / "data" / "bt-nextgen"
CACHE_PATH = PROJECT_ROOT / "data" / "btnextgen_grid.npz"
SHIPPED_PATH = PROJECT_ROOT / "config" / "btnextgen_grid.npz"
SHIPPED_CHECKSUM_PATH = PROJECT_ROOT / "config" / "btnextgen_grid.sha256"
BIN_EDGES_UM = np.logspace(np.log10(0.05), np.log10(1000.0), 2541)  # 2540 bins of 0.4%
# [M/H] -> the [alpha/M] of the files used for it (see the module docstring)
METALLICITY_ALPHA = {-0.5: 0.2, 0.0: 0.0, 0.5: 0.0}
_FILE_NAME = re.compile(r"lte(\d+)-(\d\.\d)([+-]\d\.\d)a([+-]\d\.\d)\.BT-NextGen\.7\.dat\.txt$")


def parse_name(name: str) -> tuple[float, float, float, float] | None:
    """(Teff K, log g, [M/H], [alpha/M]) from a model file's name, or None for any other file."""
    match = _FILE_NAME.search(name)
    if match is None:
        return None
    return (
        int(match[1]) * 100.0,
        float(match[2]),
        float(match[3]) + 0.0,
        float(match[4]) + 0.0,
    )  # + 0.0: no -0.0


def wanted(name: str) -> tuple[float, float, float] | None:
    """(Teff, log g, [M/H]) if this file is one the grid uses, else None."""
    parsed = parse_name(name)
    if parsed is None:
        return None
    teff, logg, mh, alpha = parsed
    return (teff, logg, mh) if METALLICITY_ALPHA.get(mh) == alpha else None


def bin_spectrum(wave_angstrom: np.ndarray, flux_lambda: np.ndarray) -> np.ndarray:
    """log10 of the F_nu (Jy) of a spectrum (F_lambda in erg/s/cm^2/Angstrom) in each bin of `BIN_EDGES_UM`.

    A bin's F_lambda is the average over the bin weighted by the spacing of the samples; a bin with no sample
    takes the log-interpolated value of its neighbours."""
    edges = BIN_EDGES_UM
    centres = np.sqrt(edges[:-1] * edges[1:])
    wave_um = np.asarray(wave_angstrom, dtype=float) * 1e-4
    spacing = np.gradient(wave_um)
    total = np.histogram(wave_um, bins=edges, weights=np.asarray(flux_lambda, dtype=float) * spacing)[0]
    width = np.histogram(wave_um, bins=edges, weights=spacing)[0]
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(width > 0, total / width, np.nan)  # erg/s/cm^2/Angstrom
    flux_nu_jy = mean * 1e8 * (centres * 1e-4) ** 2 / LIGHT_SPEED_CM_S * 1e23  # per cm, then per Hz, then Jy
    log_flux = np.log10(np.maximum(flux_nu_jy, 1e-30))
    empty = ~np.isfinite(log_flux)
    if empty.any() and not empty.all():
        log_flux[empty] = np.interp(np.log10(centres[empty]), np.log10(centres[~empty]), log_flux[~empty])
    return log_flux


def _read_spectrum(data: bytes) -> tuple[np.ndarray, np.ndarray]:
    import pandas as pd

    table = pd.read_csv(io.BytesIO(data), comment="#", sep=r"\s+", header=None, engine="c", dtype=float)
    return table[0].to_numpy(), table[1].to_numpy()


def _fill_missing_logg(log_flux: np.ndarray, present: np.ndarray, loggs: np.ndarray) -> np.ndarray:
    """Fill the nodes absent from `present` ([mh, logg, teff]) by linear extrapolation in log g from the two
    nearest present nodes of the same Teff and [M/H]; returns the mask of the nodes filled."""
    filled = ~present
    for i_mh in range(log_flux.shape[0]):
        for i_teff in range(log_flux.shape[2]):
            have = np.flatnonzero(present[i_mh, :, i_teff])
            if len(have) < 2:
                if len(have) == 0:
                    raise ValueError("a Teff has no model at any log g")
                for i_logg in np.flatnonzero(filled[i_mh, :, i_teff]):
                    log_flux[i_mh, i_logg, i_teff] = log_flux[i_mh, have[0], i_teff]
                continue
            for i_logg in np.flatnonzero(filled[i_mh, :, i_teff]):
                nearest = have[np.argsort(np.abs(loggs[have] - loggs[i_logg]))[:2]]
                a, b = sorted(nearest)
                slope = (log_flux[i_mh, b, i_teff] - log_flux[i_mh, a, i_teff]) / (loggs[b] - loggs[a])
                log_flux[i_mh, i_logg, i_teff] = log_flux[i_mh, b, i_teff] + slope * (
                    loggs[i_logg] - loggs[b]
                )
    return filled


def _members(source: Path):  # noqa: ANN202
    """(name, bytes) of every model file in a .tgz or a folder; the bytes are read only for wanted files."""
    if source.is_dir():
        for path in sorted(source.rglob("*.dat.txt")):
            if wanted(path.name):
                yield path.name, path.read_bytes()
        return
    with tarfile.open(source, "r:gz") as archive:
        for member in archive:
            if member.isfile() and wanted(member.name):
                yield member.name, archive.extractfile(member).read()  # type: ignore[union-attr]


def build_grid(source: Path = SOURCE_DIR) -> PhoenixGrid:
    """Read the model files in a .tgz (or the .tgz inside a folder, or a folder of extracted files) and bin
    them into a grid. Slow: see the module docstring. Raises FileNotFoundError if there are no models."""
    source = Path(source)
    if source.is_dir() and not any(source.rglob("*.dat.txt")):
        archives = sorted(source.glob("*.tgz"))
        if archives:
            source = archives[0]
    spectra: dict[tuple[float, float, float], np.ndarray] = {}
    for name, data in _members(source):
        wave, flux = _read_spectrum(data)
        spectra[wanted(name)] = bin_spectrum(wave, flux)  # type: ignore[index]
        logger.info("binned %s (%d of the models)", name, len(spectra))
    if not spectra:
        raise FileNotFoundError(f"no BT-NextGen model files in {source}")
    teffs = np.array(sorted({k[0] for k in spectra}))
    loggs = np.array(sorted({k[1] for k in spectra}))
    mhs = np.array(sorted({k[2] for k in spectra}))
    centres = np.sqrt(BIN_EDGES_UM[:-1] * BIN_EDGES_UM[1:])
    grid = np.full((len(mhs), len(loggs), len(teffs), len(centres)), np.nan, dtype=np.float32)
    present = np.zeros(grid.shape[:3], dtype=bool)
    for (teff, logg, mh), log_flux in spectra.items():
        index = (list(mhs).index(mh), list(loggs).index(logg), list(teffs).index(teff))
        grid[index] = log_flux
        present[index] = True
    filled = _fill_missing_logg(grid, present, loggs)
    return PhoenixGrid(teffs, loggs, mhs, centres, grid, name=NAME, filled=filled)


def verify_shipped_grid(path: Path = SHIPPED_PATH, checksum_path: Path = SHIPPED_CHECKSUM_PATH) -> None:
    """Raise ValueError unless the committed grid matches its recorded SHA-256 (a changed or damaged file)."""
    expected = checksum_path.read_text().split()[0]
    if file_checksum(path) != expected:
        raise ValueError(f"{path} does not match {checksum_path.name}: the grid was changed or damaged")


def grid_available(cache: Path = CACHE_PATH, shipped: Path = SHIPPED_PATH, source: Path = SOURCE_DIR) -> bool:
    """True if `load_grid` can find a grid: a cache, the committed copy, or the model files."""
    return cache.exists() or shipped.exists() or source.exists()


def load_grid(
    source: Path = SOURCE_DIR,
    cache: Path = CACHE_PATH,
    shipped: Path = SHIPPED_PATH,
    checksum_path: Path = SHIPPED_CHECKSUM_PATH,
) -> PhoenixGrid:
    """The binned BT-NextGen grid: the cache if there is one, else the committed copy (checked against its
    SHA-256), else built from the model files (about 15 minutes) and cached."""
    if cache.exists():
        return read_cache(cache)
    if shipped.exists():
        verify_shipped_grid(shipped, checksum_path)
        return read_cache(shipped)
    if not source.exists():
        raise FileNotFoundError(
            f"no BT-NextGen grid: none of {cache}, {shipped} or the models in {source} exist"
        )
    logger.warning("building the BT-NextGen cache from %s: this takes about 15 minutes", source)
    grid = build_grid(source)
    save_grid(grid, cache)
    return grid
