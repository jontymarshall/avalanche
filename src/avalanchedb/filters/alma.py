"""ALMA effective filters: the continuum of an observation is the flux in its spectral windows.

An ALMA continuum image is made from several spectral windows (spws), each a few GHz wide, with gaps between
them. The effective filter is 1 inside every window and 0 elsewhere (the atmosphere is ignored), the approach
of `gen_alma_effective_filter_curve.py` in the ampere repository. The standard setups below are those of the
ALMA continuum observing modes; the REASONS survey states its own Band 6 setup, which is added as
`ALMA/ALMA.B6.REASONS`.
"""

import numpy as np

from avalanchedb.filters.library import FilterCurve

LIGHT_SPEED_UM_GHZ = 299792.458  # c in micron GHz: wavelength_um = this / frequency_GHz
FREQUENCY_STEP_GHZ = 0.05  # sample spacing; fine enough to resolve the gaps between windows
EDGE_MARGIN = 0.01  # zero-transmission samples beyond the outer windows, as a fraction of frequency

# spectral windows in GHz, (start, end)
STANDARD_WINDOWS: dict[str, list[tuple[float, float]]] = {
    "B1": [(35, 37), (37, 39), (39, 41), (41, 43)],
    "B3": [(85, 87), (87, 89), (97, 99), (99, 101)],
    "B4": [(137, 139), (139, 141), (149, 151), (151, 153)],
    "B5": [(195, 197), (197, 199), (207, 209), (209, 211)],
    "B6": [(213, 214), (214, 216), (228, 230), (230, 232)],
    "B7": [(335.5, 337.5), (337.5, 339.5), (347.5, 349.5), (349.5, 351.5)],
    "B8": [(397, 399), (399, 401), (409, 411), (411, 413)],
    "B9": [(659, 661), (661, 663), (663, 665), (665, 667), (675, 677), (677, 679), (679, 681), (681, 683)],
    "B10": [(849.3, 851.2), (851.3, 853.3), (853.3, 855.2), (855.3, 857.2),
            (865.3, 867.2), (867.3, 869.2), (869.3, 871.2), (871.3, 873.2)],
}  # fmt: skip

# The REASONS Band 6 setup (Matra et al. 2025): two 2 GHz windows centred at 243.1 and 245.1 GHz, and two
# 1.875 GHz windows centred at 227.2 and 230.1 GHz
REASONS_B6_WINDOWS = [
    (243.1 - 1.0, 243.1 + 1.0),
    (245.1 - 1.0, 245.1 + 1.0),
    (227.2 - 0.9375, 227.2 + 0.9375),
    (230.1 - 0.9375, 230.1 + 0.9375),
]


def alma_filter(name: str, windows: list[tuple[float, float]], source: str) -> FilterCurve:
    """The effective filter of spectral windows (GHz): transmission 1 inside them, 0 between and beyond.

    Windows that touch are one block. Wavelengths run upward (frequencies downward), and the detector is
    "energy"-weighted in the sense that every sample counts equally in frequency.
    """
    low = min(start for start, _end in windows)
    high = max(end for _start, end in windows)
    frequency = np.arange(
        low * (1 - EDGE_MARGIN), high * (1 + EDGE_MARGIN) + FREQUENCY_STEP_GHZ, FREQUENCY_STEP_GHZ
    )
    inside = np.zeros_like(frequency, dtype=bool)
    for start, end in windows:
        inside |= (frequency > start) & (frequency < end)
    wave_um = LIGHT_SPEED_UM_GHZ / frequency[::-1]
    reference_ghz = float(np.mean(frequency[inside]))
    return FilterCurve(
        name=name,
        wave_um=wave_um,
        transmission=inside[::-1].astype(float),
        detector="energy",
        reference_um=LIGHT_SPEED_UM_GHZ / reference_ghz,
        source=source,
    )


def alma_filters() -> list[FilterCurve]:
    """The standard continuum filters of every band, and the REASONS Band 6 filter."""
    source = (
        "Standard ALMA continuum spectral windows (ampere gen_alma_effective_filter_curve.py), no atmosphere"
    )
    curves = [alma_filter(f"ALMA/ALMA.{band}", windows, source) for band, windows in STANDARD_WINDOWS.items()]
    reasons = "REASONS survey Band 6 correlator setup (Matra et al. 2025), no atmosphere"
    curves.append(alma_filter("ALMA/ALMA.B6.REASONS", REASONS_B6_WINDOWS, reasons))
    return curves
