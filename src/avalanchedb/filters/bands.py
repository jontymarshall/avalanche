"""Photometry band names -> filters, and the weights that turn a model spectrum into a band flux.

A catalog quotes a flux density for a reference spectrum (F_nu constant, or proportional to 1/nu, ...): the
flux density of that spectrum which gives the signal the instrument saw. For a model spectrum F_nu(lambda) the
equivalent quoted flux is

    F_quoted = sum_i F_nu(lambda_i) w_i,    w_i = T_i g_i dlambda_i / sum_j R_j T_j g_j dlambda_j

where T is the filter's transmission, g = 1/lambda for a photon-counting detector (1/lambda^2 for an energy
detector), and R the reference spectrum scaled to 1 at its reference wavelength. `response_for` gives the
wavelengths lambda_i and weights w_i of a band, so the fit evaluates its model once on those wavelengths and
takes one dot product. The mapping from band names to filters is `config/filters.yaml`.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np
import yaml

from avalanchedb.filters.library import FilterCurve, load_library

DEFAULT_MAPPING_PATH = Path(__file__).resolve().parents[3] / "config" / "filters.yaml"
MAX_SAMPLES = (
    400  # a longer filter curve is thinned to this many wavelengths: the fit evaluates a model on each
)
HC_OVER_K_UM_K = 14387.77  # h c / k in micron kelvin


@dataclass(frozen=True)
class BandSpec:
    """One line of config/filters.yaml."""

    filter: str | None  # None for a band that is a flat flux density at one wavelength (needs no filter)
    index: float = 0.0  # reference spectrum F_nu ~ nu^-index
    blackbody_k: float | None = None  # or a blackbody of this temperature
    reference_um: float | None = None


@dataclass(frozen=True)
class BandResponse:
    """What a band needs from a model: evaluate it at `wave_um`, then `weights @ flux` is the quoted flux."""

    band: str
    filter: str
    wave_um: np.ndarray
    weights: np.ndarray
    flat: bool  # the reference spectrum is constant in F_nu, so no colour correction ever applies

    def apply(self, flux_jy: np.ndarray) -> float:
        return float(self.weights @ flux_jy)


@dataclass(frozen=True)
class BandMap:
    exact: dict[str, BandSpec]
    patterns: tuple[tuple[re.Pattern[str], BandSpec], ...]

    def spec_for(self, band: str) -> BandSpec | None:
        if band in self.exact:
            return self.exact[band]
        return next((spec for pattern, spec in self.patterns if pattern.fullmatch(band)), None)


def _spec(entry: dict) -> BandSpec:
    return BandSpec(
        filter=None if entry.get("monochromatic") else entry["filter"],
        index=float(entry.get("index", 0.0)),
        blackbody_k=entry.get("blackbody_k"),
        reference_um=entry.get("reference_um"),
    )


@cache
def load_mapping(path: Path = DEFAULT_MAPPING_PATH) -> BandMap:
    """Read config/filters.yaml (cached)."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    exact = {band: _spec(entry) for band, entry in document.get("bands", {}).items()}
    patterns = tuple((re.compile(item["match"]), _spec(item)) for item in document.get("patterns", []))
    return BandMap(exact, patterns)


def wanted_filters() -> set[str]:
    """Names of every filter config/filters.yaml refers to."""
    mapping = load_mapping()
    specs = [*mapping.exact.values(), *(spec for _pattern, spec in mapping.patterns)]
    return {spec.filter for spec in specs if spec.filter is not None}


def _reference_spectrum(wave_um: np.ndarray, spec: BandSpec, reference_um: float) -> np.ndarray:
    """The catalog's reference spectrum F_nu(lambda), equal to 1 at `reference_um`."""
    if spec.blackbody_k is not None:

        def planck(wave: np.ndarray) -> np.ndarray:
            return wave**-3 / np.expm1(HC_OVER_K_UM_K / (wave * spec.blackbody_k))

        return planck(wave_um) / planck(np.array(reference_um))
    return (wave_um / reference_um) ** spec.index


def _thinned(curve: FilterCurve) -> tuple[np.ndarray, np.ndarray]:
    if len(curve.wave_um) <= MAX_SAMPLES:
        return curve.wave_um, curve.transmission
    wave = np.geomspace(curve.wave_um[0], curve.wave_um[-1], MAX_SAMPLES)
    return wave, np.interp(wave, curve.wave_um, curve.transmission)


def band_weights(band: str, curve: FilterCurve, spec: BandSpec) -> BandResponse:
    """Wavelengths and weights of `curve` for a catalog whose reference spectrum is `spec`'s."""
    wave, transmission = _thinned(curve)
    reference_um = spec.reference_um or curve.reference_um or float(np.sqrt(wave[0] * wave[-1]))
    detector = 1.0 / wave if curve.detector == "photon" else 1.0 / wave**2
    edges = np.concatenate(([wave[0]], (wave[1:] + wave[:-1]) / 2, [wave[-1]]))
    width = np.diff(edges)
    signal = np.clip(transmission, 0.0, None) * detector * width
    norm = float(np.sum(_reference_spectrum(wave, spec, reference_um) * signal))
    if norm <= 0:
        raise ValueError(f"filter {curve.name} passes nothing")
    return BandResponse(
        band, curve.name, wave, signal / norm, flat=spec.blackbody_k is None and spec.index == 0
    )


def response_for(
    band: str, library: dict[str, FilterCurve] | None = None, mapping: BandMap | None = None
) -> BandResponse | None:
    """The band's response, or None when the band has no filter in the mapping or the library lacks it."""
    if library is None and mapping is None:
        return _default_response(band)
    library = load_library() if library is None else library
    spec = (mapping or load_mapping()).spec_for(band)
    if spec is None or spec.filter not in library:
        return None
    return band_weights(band, library[spec.filter], spec)


@cache
def _default_response(band: str) -> BandResponse | None:
    return response_for(band, load_library(), load_mapping())


def missing_bands(
    bands: Iterable[str], library: dict[str, FilterCurve] | None = None, mapping: BandMap | None = None
) -> list[str]:
    """The band names (each once, sorted) that have no usable filter, so they are fitted at one wavelength.

    A band listed as `monochromatic` (a spectrum bin, a radio flux density) never needs one."""
    chosen = mapping or load_mapping()
    missing = set()
    for band in bands:
        spec = chosen.spec_for(band)
        if spec is not None and spec.filter is None:
            continue
        if response_for(band, library, mapping) is None:
            missing.add(band)
    return sorted(missing)
