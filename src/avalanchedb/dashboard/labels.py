"""Readable names, units and power-of-ten scales for the group table's columns.

A column called `disk_fractional_luminosity` is shown as "Disk fractional luminosity", and its values are
plotted in units of 10⁻⁶ so the axis reads 1, 10, 100 instead of 1e-06, 1e-05, 1e-04.
"""

import math

import numpy as np

UNIT_SUFFIXES = {
    "pc": "pc", "au": "au", "k": "K", "myr": "Myr", "deg": "°", "mas": "mas", "masyr": "mas/yr",
    "mearth": "M⊕", "um": "µm", "jy": "Jy", "arcsec": "″",
}  # fmt: skip
# columns whose generated name would read badly
KNOWN = {
    "main_id": ("Name", ""),
    "spectral_type": ("Spectral type", ""),
    "ra_deg": ("Right ascension", "°"),
    "dec_deg": ("Declination", "°"),
    "parallax_mas": ("Parallax", "mas"),
    "distance_pc": ("Distance", "pc"),
    "pm_ra_masyr": ("Proper motion in RA", "mas/yr"),
    "pm_dec_masyr": ("Proper motion in Dec", "mas/yr"),
    "lstar": ("Stellar luminosity", "L☉"),
    "rstar": ("Stellar radius", "R☉"),
    "tstar": ("Stellar temperature", "K"),
    "mstar": ("Stellar mass", "M☉"),
    "logg": ("Surface gravity, log g", "cgs"),
    "feh": ("Metallicity [Fe/H]", "dex"),
    "age_myr": ("Age", "Myr"),
    "moving_group": ("Moving group", ""),
    "disk_fractional_luminosity": ("Disk fractional luminosity", ""),
    "disk_dust_temperature_k": ("Dust temperature", "K"),
    "disk_blackbody_radius_au": ("Blackbody radius", "au"),
    "disk_dust_mass_mearth": ("Dust mass", "M⊕"),
    "disk_mass_mearth": ("Disk mass", "M⊕"),
    "disk_size_exponent": ("Grain size exponent q", ""),
    "disk_amin_um": ("Smallest grain size a_min", "µm"),
    "disk_model_radius": ("Dust model radius", ""),
}
WORDS = {
    "ra": "RA",
    "dec": "Dec",
    "pm": "proper motion",
    "id": "ID",
    "mm": "mm",
    "lstar": "stellar luminosity",
}
SUPERSCRIPT = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")
NATURAL_RANGE = (1e-2, 1e4)  # values whose typical size is in here are shown as they are
# Columns always shown in a fixed unit of 10^exponent, whatever the values, so every table and plot agrees.
# The database keeps the actual values; only what the user sees is scaled.
DISPLAY_EXPONENTS = {"disk_fractional_luminosity": -6, "fractional_luminosity": -6}


def split_column(name: str) -> tuple[str, str]:
    """(readable label, unit) of a column name; the unit is empty for a pure number or text."""
    if name in KNOWN:
        return KNOWN[name]
    parts = name.split("_")
    unit = ""
    if len(parts) > 1 and parts[-1] in UNIT_SUFFIXES:
        unit = UNIT_SUFFIXES[parts.pop()]
    words = [WORDS.get(part, part) for part in parts]
    text = " ".join(words)
    return text[:1].upper() + text[1:], unit


def label_with_unit(name: str) -> str:
    """ "Distance (pc)": the readable name with its unit (and fixed scale), for menus."""
    return header(name)


def power_text(exponent: int) -> str:
    """ "×10⁻⁶" for -6, "" for 0."""
    return f"×10{str(exponent).translate(SUPERSCRIPT)}" if exponent else ""


def scale_exponent(values: list[float | None]) -> int:
    """The power of ten (a multiple of 3) that brings the typical value of `values` into a readable size.

    Typical = the median of the values that are not zero. Values between 0.01 and 10 000 are left alone.
    """
    sizes = [abs(v) for v in values if v not in (None, 0) and math.isfinite(v)]
    if not sizes:
        return 0
    typical = float(np.median(sizes))
    if NATURAL_RANGE[0] <= typical < NATURAL_RANGE[1]:
        return 0
    return 3 * math.floor(math.log10(typical) / 3)


def exponent_for(name: str, values: list[float | None]) -> int:
    """The power of ten a column is shown in: its fixed display unit, else one that suits `values`."""
    return DISPLAY_EXPONENTS[name] if name in DISPLAY_EXPONENTS else scale_exponent(values)


def header(name: str) -> str:
    """A table heading: the readable name, unit and fixed scale, e.g. "Disk fractional luminosity (×10⁻⁶)"."""
    return axis_title(name, DISPLAY_EXPONENTS.get(name, 0))


def axis_title(name: str, exponent: int = 0) -> str:
    """ "Disk fractional luminosity (×10⁻⁶)" or "Dust mass (×10⁻³ M⊕)": the name, then the scale and unit."""
    label, unit = split_column(name)
    inside = " ".join(part for part in (power_text(exponent), unit) if part)
    return f"{label} ({inside})" if inside else label
