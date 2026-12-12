"""Download filter curves from the Spanish Virtual Observatory (SVO) filter profile service.

    fetch_svo_filter("WISE/WISE.W3")     one `FilterCurve`, with its detector type and reference wavelength

The service answers an identifier with a VOTable holding the curve (wavelength in Angstrom) and facts about
it. Network calls in this package are made only here; tests give `fetch_svo_filter` a fake `get`.
"""

import io
from collections.abc import Callable
from datetime import UTC, datetime

import numpy as np
import requests
from astropy.io.votable import parse

from avalanchedb.filters.library import FilterCurve

SVO_URL = "http://svo2.cab.inta-csic.es/theory/fps/fps.php"
ANGSTROM_PER_UM = 1e4
TIMEOUT_SECONDS = 60

Get = Callable[..., requests.Response]


class FilterNotFoundError(LookupError):
    """SVO does not know the filter, or its answer holds no curve."""


def curve_from_votable(svo_id: str, content: bytes, fetched: datetime | None = None) -> FilterCurve:
    """Turn SVO's VOTable answer into a `FilterCurve` (the transmission is as SVO gives it)."""
    try:
        votable = parse(io.BytesIO(content))
        data = votable.get_first_table().to_table()
    except Exception as error:  # noqa: BLE001 - an HTML error page or an empty answer
        raise FilterNotFoundError(f"{svo_id}: unreadable answer from SVO ({type(error).__name__})") from error
    if len(data) < 2 or "Wavelength" not in data.colnames:
        raise FilterNotFoundError(f"{svo_id}: SVO returned no transmission curve")
    wave = np.asarray(data["Wavelength"], dtype=float) / ANGSTROM_PER_UM
    transmission = np.asarray(data["Transmission"], dtype=float)
    order = np.argsort(wave)
    facts = {item.name: item.value for item in votable.iter_fields_and_params() if hasattr(item, "value")}
    reference = facts.get("WavelengthRef")
    when = (fetched or datetime.now(UTC)).date().isoformat()
    return FilterCurve(
        name=svo_id,
        wave_um=wave[order],
        transmission=transmission[order],
        detector="photon" if str(facts.get("DetectorType", "1")) == "1" else "energy",
        reference_um=float(reference) / ANGSTROM_PER_UM if reference else None,
        source=f"SVO filter profile service {SVO_URL}?ID={svo_id}, downloaded {when}",
    )


def fetch_svo_filter(svo_id: str, get: Get = requests.get) -> FilterCurve:
    """Download the filter `svo_id` ("Facility/Instrument.Band"); FilterNotFoundError if SVO has none."""
    response = get(SVO_URL, params={"ID": svo_id}, timeout=TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise FilterNotFoundError(f"{svo_id}: SVO answered HTTP {response.status_code}")
    return curve_from_votable(svo_id, response.content)
