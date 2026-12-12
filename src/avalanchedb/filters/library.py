"""The filter library: transmission curves stored as small CSV files in `config/filters/`.

Each file is one filter, named after its SVO identifier with "/" written as "_" (`WISE_WISE.W3.csv`). Lines
at the top starting with "#" give `key: value` facts (where the curve came from, whether the detector counts
photons or energy, the reference wavelength), then a `wavelength_um,transmission` table follows. The files are
committed, so the database works without any download; `scripts/fetch_filters.py` adds filters from the
Spanish Virtual Observatory (SVO) and builds the ALMA ones.

The curves follow pyphot's conventions (a transmission against wavelength and a `photon` or `energy`
detector type), so `pyphot_filter` can hand any of them to pyphot.
"""

import sys
import types
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np

FILTER_DIR = Path(__file__).resolve().parents[3] / "config" / "filters"
DETECTOR_TYPES = ("photon", "energy")


@dataclass(frozen=True)
class FilterCurve:
    """One filter: transmission against wavelength (micron), as the detector responds to it."""

    name: str  # the SVO identifier, e.g. "WISE/WISE.W3", or "ALMA/ALMA.B6.REASONS"
    wave_um: np.ndarray = None  # type: ignore[assignment]
    transmission: np.ndarray = None  # type: ignore[assignment]
    detector: str = "photon"  # "photon" (counts photons) or "energy" (bolometer)
    reference_um: float | None = None  # the filter's reference wavelength, when the source gives one
    source: str = ""  # where the curve came from, with the download date

    def __post_init__(self) -> None:
        if self.detector not in DETECTOR_TYPES:
            raise ValueError(f"{self.name}: detector must be one of {DETECTOR_TYPES}, not {self.detector!r}")
        if len(self.wave_um) != len(self.transmission) or len(self.wave_um) < 2:
            raise ValueError(f"{self.name}: needs matching wavelength and transmission columns")
        if np.any(np.diff(self.wave_um) <= 0):
            raise ValueError(f"{self.name}: wavelengths must increase")

    @property
    def filename(self) -> str:
        return file_stem(self.name) + ".csv"


def tophat_filter(name: str, low_um: float, high_um: float, source: str, samples: int = 200) -> FilterCurve:
    """A filter that passes everything between two wavelengths (micron) equally, with zeros just outside."""
    margin = 0.01 * (high_um - low_um)
    wave = np.concatenate(([low_um - margin], np.linspace(low_um, high_um, samples), [high_um + margin]))
    transmission = np.concatenate(([0.0], np.ones(samples), [0.0]))
    return FilterCurve(
        name=name,
        wave_um=wave,
        transmission=transmission,
        detector="photon",
        reference_um=(low_um + high_um) / 2,
        source=source,
    )


def file_stem(name: str) -> str:
    """The file name (without ".csv") of the filter called `name`."""
    return name.replace("/", "_")


def write_filter(curve: FilterCurve, directory: Path = FILTER_DIR) -> Path:
    """Save `curve` in the library directory and return the file's path."""
    directory.mkdir(parents=True, exist_ok=True)
    lines = [f"# name: {curve.name}", f"# detector: {curve.detector}"]
    if curve.reference_um is not None:
        lines.append(f"# reference_um: {curve.reference_um:.6g}")
    lines.append(f"# source: {curve.source}")
    lines.append("wavelength_um,transmission")
    lines += [f"{w:.9g},{t:.6g}" for w, t in zip(curve.wave_um, curve.transmission, strict=True)]
    path = directory / curve.filename
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def read_filter(path: Path) -> FilterCurve:
    """Read one filter file."""
    facts: dict[str, str] = {}
    waves: list[float] = []
    values: list[float] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            key, _, text = line[1:].partition(":")
            facts[key.strip()] = text.strip()
        elif line and not line.startswith("wavelength"):
            wave, value = line.split(",")
            waves.append(float(wave))
            values.append(float(value))
    reference = facts.get("reference_um")
    return FilterCurve(
        name=facts["name"],
        wave_um=np.array(waves),
        transmission=np.array(values),
        detector=facts.get("detector", "photon"),
        reference_um=float(reference) if reference else None,
        source=facts.get("source", ""),
    )


@cache
def load_library(directory: Path = FILTER_DIR) -> dict[str, FilterCurve]:
    """Every filter in the library directory, by name (cached)."""
    if not directory.is_dir():
        return {}
    curves = [read_filter(path) for path in sorted(directory.glob("*.csv"))]
    return {curve.name: curve for curve in curves}


def pyphot_filter(curve: FilterCurve):  # noqa: ANN201
    """The same filter as a `pyphot.Filter`, for cross-checks and for building a pyphot library.

    pyphot 2.1 needs the Unix-only `fcntl` and `termios` modules just to size a progress bar, so on Windows
    harmless stand-ins are put in place before it is imported.
    """
    for module in ("fcntl", "termios"):
        if module not in sys.modules:
            try:
                __import__(module)
            except ImportError:
                stand_in = types.ModuleType(module)
                stand_in.ioctl = lambda *args, **kwargs: b""  # type: ignore[attr-defined]
                stand_in.TIOCGWINSZ = 0  # type: ignore[attr-defined]
                sys.modules[module] = stand_in
    import pyphot

    return pyphot.Filter(
        curve.wave_um, curve.transmission, name=curve.name, dtype=curve.detector, unit="micron"
    )
