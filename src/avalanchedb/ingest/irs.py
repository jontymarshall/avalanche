"""Spitzer IRS spectra (IRSA "IRS Enhanced Products"), binned into a few photometric points for the SED fit.

    find_spectrum(ra, dec)             the Enhanced Products record of the target nearest a position, or None
    fetch_spectrum(record)             the merged 5-38 micron spectrum (wavelength, flux, error) of a record
    bin_spectrum(spectrum, edges)      weighted mean flux and its error in each wavelength bin
    rows_for(label, bins, ...)         standard paper-CSV rows (`avalanchedb.ingest.papers`) for the bins

A spectrum has hundreds of correlated points; the fit gets about a dozen log-spaced bins, each a point named
`IRS.<wavelength>um` (a flat flux density at the bin's mean wavelength: no filter is needed).
`scripts/export_irs_spectrum.py` writes the rows to `config/papers/IRSA-IRS-Enhanced.csv`, which
`stored_sources` applies to the star like any paper. This is the only module that talks to IRSA; tests give it
a fake `get`.
"""

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import requests

from avalanchedb.ingest.papers import CSV_COLUMNS

IRSA_URL = "https://irsa.ipac.caltech.edu"
TIMEOUT_SECONDS = 90
SEARCH_RADIUS_DEG = 0.01  # 36 arcsec: the Enhanced Products are pointed observations of one target
DEFAULT_BINS = 14
MIN_WAVELENGTH_UM, MAX_WAVELENGTH_UM = 5.3, 37.0  # the edges of the merged spectrum are noisy
MIN_POINTS_PER_BIN = 3
BIBCODE = "IRSA-IRS-Enhanced"  # the curated CSV's name: there is no paper, the data are the IRSA archive's

Get = Callable[..., requests.Response]


class SpectrumNotFoundError(LookupError):
    """IRSA has no Enhanced Products spectrum near that position."""


@dataclass(frozen=True)
class Spectrum:
    wave_um: np.ndarray
    flux_jy: np.ndarray
    error_jy: np.ndarray
    source: str  # the table's address at IRSA
    target: str  # the observer's object name
    campaign: str  # Spitzer campaign ID, e.g. IRSX005800


@dataclass(frozen=True)
class Bin:
    wave_um: float  # the mean wavelength of the points in the bin
    flux_jy: float
    error_jy: float
    n_points: int
    low_um: float
    high_um: float


def find_spectrum(ra_deg: float, dec_deg: float, get: Get = requests.get) -> dict[str, str] | None:
    """The IRS Enhanced Products record nearest (ra, dec): its target, campaign and table address, or None."""
    query = (
        "SELECT object, campname, heritagefilename, xtable, ra, dec FROM irs_enhv211 "
        "WHERE CONTAINS(POINT('ICRS', ra, dec), "
        f"CIRCLE('ICRS', {ra_deg}, {dec_deg}, {SEARCH_RADIUS_DEG})) = 1"
    )
    response = get(f"{IRSA_URL}/TAP/sync", params={"QUERY": query, "FORMAT": "csv"}, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    records = list(csv.DictReader(io.StringIO(response.text)))
    if not records:
        return None

    def distance(record: dict[str, str]) -> float:
        dra = (float(record["ra"]) - ra_deg) * np.cos(np.radians(dec_deg))
        return float(np.hypot(dra, float(record["dec"]) - dec_deg))

    return min(records, key=distance)


def table_url(record: dict[str, str]) -> str:
    """The address of a record's merged spectrum: its `xtable` cell is an HTML link to it."""
    start = record["xtable"].index('href="') + len('href="')
    return IRSA_URL + record["xtable"][start : record["xtable"].index('"', start)]


def parse_table(text: str, source: str = "") -> Spectrum:
    """Read an Enhanced Products merged-spectrum table (IPAC format: `\\KEY = value` headers, then columns
    order | wavelength (micron) | flux density (Jy) | error (Jy) | bit-flag). Flagged points are dropped."""
    header: dict[str, str] = {}
    waves, fluxes, errors = [], [], []
    for line in text.splitlines():
        if line.startswith("\\") and "=" in line:
            key, _, rest = line[1:].partition("=")
            header[key.strip()] = rest.split("/")[0].strip().strip("'")
        elif line.strip() and line[0] not in "|\\":
            parts = line.split()
            if len(parts) >= 5 and int(parts[4]) == 0:
                waves.append(float(parts[1]))
                fluxes.append(float(parts[2]))
                errors.append(float(parts[3]))
    if not waves:
        raise SpectrumNotFoundError("the table holds no unflagged spectrum points")
    order = np.argsort(waves)
    return Spectrum(
        np.array(waves)[order], np.array(fluxes)[order], np.array(errors)[order],
        source, header.get("OBJECT", ""), header.get("CAMPAIGN", ""),
    )  # fmt: skip


def fetch_spectrum(record: dict[str, str], get: Get = requests.get) -> Spectrum:
    url = table_url(record)
    response = get(url, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return parse_table(response.text, source=url)


def bin_spectrum(
    spectrum: Spectrum,
    n_bins: int = DEFAULT_BINS,
    low_um: float = MIN_WAVELENGTH_UM,
    high_um: float = MAX_WAVELENGTH_UM,
) -> list[Bin]:
    """Log-spaced bins of the spectrum: each is the inverse-variance weighted mean flux at the points' mean
    wavelength. The error is the larger of the propagated errors and the scatter of the points about the mean
    (divided by the square root of their number), so a ragged bin is not given a falsely small error."""
    edges = np.geomspace(low_um, high_um, n_bins + 1)
    bins = []
    for low, high in zip(edges[:-1], edges[1:], strict=True):
        keep = (spectrum.wave_um >= low) & (spectrum.wave_um < high) & (spectrum.error_jy > 0)
        n = int(np.sum(keep))
        if n < MIN_POINTS_PER_BIN:
            continue
        flux, error = spectrum.flux_jy[keep], spectrum.error_jy[keep]
        weights = 1.0 / error**2
        mean = float(np.sum(weights * flux) / np.sum(weights))
        propagated = float(1.0 / np.sqrt(np.sum(weights)))
        scatter = float(np.std(flux, ddof=1) / np.sqrt(n))
        bins.append(Bin(float(np.mean(spectrum.wave_um[keep])), mean, max(propagated, scatter), n, low, high))
    return bins


def rows_for(label: str, bins: list[Bin], spectrum: Spectrum) -> list[dict[str, str]]:
    """Standard paper-CSV rows (flux in Jy) for the bins of one target's spectrum."""
    rows = []
    for item in bins:
        rows.append(
            {
                "object": label, "parameter": "flux", "value": f"{item.flux_jy:.6g}",
                "err_lo": f"{item.error_jy:.3g}", "err_hi": f"{item.error_jy:.3g}", "unit": "Jy",
                "regime": "thermal_ir", "instrument": "IRS", "wavelength_um": f"{item.wave_um:.3f}",
                "note": f"{spectrum.campaign} {item.low_um:.1f}-{item.high_um:.1f} um, {item.n_points} pts",
            }
        )  # fmt: skip
    return rows


def write_csv(path, rows: list[dict[str, str]]) -> None:  # noqa: ANN001
    """Write `rows` as a standard paper CSV (every column of `CSV_COLUMNS`, blanks where empty)."""
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows({column: row.get(column, "") for column in CSV_COLUMNS} for row in rows)
