import numpy as np
import pytest
from test_sed import GRID, make_star

from avalanchedb.filters import bands as bands_module
from avalanchedb.filters.alma import REASONS_B6_WINDOWS, alma_filter, alma_filters
from avalanchedb.filters.bands import (
    BandSpec,
    band_weights,
    load_mapping,
    missing_bands,
    response_for,
    wanted_filters,
)
from avalanchedb.filters.library import (
    FilterCurve,
    load_library,
    pyphot_filter,
    read_filter,
    tophat_filter,
    write_filter,
)
from avalanchedb.filters.svo import FilterNotFoundError, curve_from_votable, fetch_svo_filter
from avalanchedb.sed.fit import fit_star_sed, photometer_for
from avalanchedb.sed.stellar import Photometer

VOTABLE = b"""<?xml version="1.0"?>
<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">
 <RESOURCE type="results">
  <TABLE name="Test.Filter">
   <PARAM name="filterID" value="Test/Test.F" datatype="char" arraysize="*"/>
   <PARAM name="DetectorType" value="1" datatype="char" arraysize="*"/>
   <PARAM name="WavelengthRef" value="20000" unit="Angstrom" datatype="double"/>
   <FIELD name="Wavelength" datatype="double" unit="Angstrom"/>
   <FIELD name="Transmission" datatype="double"/>
   <DATA><TABLEDATA>
    <TR><TD>30000</TD><TD>0.0</TD></TR>
    <TR><TD>20000</TD><TD>1.0</TD></TR>
    <TR><TD>10000</TD><TD>0.0</TD></TR>
   </TABLEDATA></DATA>
  </TABLE>
 </RESOURCE>
</VOTABLE>"""


class Answer:
    def __init__(self, status: int, content: bytes) -> None:
        self.status_code, self.content = status, content


# --- the committed library ---


def test_every_filter_the_mapping_names_is_in_the_library() -> None:
    assert wanted_filters() <= set(load_library()), sorted(wanted_filters() - set(load_library()))


def test_the_band_names_the_sons_ingest_writes_all_have_a_filter() -> None:
    from avalanchedb.ingest.sons import BANDS

    mapping = bands_module.load_mapping()
    for band, _wavelength, _sigma in BANDS.values():
        assert mapping.spec_for(band) is not None, band  # was: "no filter for SCUBA2.450, SCUBA2.850"


def test_a_filter_survives_writing_and_reading(tmp_path) -> None:  # noqa: ANN001
    curve = FilterCurve(
        "Test/Test.F", np.array([1.0, 2.0, 3.0]), np.array([0.0, 1.0, 0.0]), "energy", 2.0, "x"
    )
    again = read_filter(write_filter(curve, tmp_path))
    assert again.name == "Test/Test.F" and again.detector == "energy" and again.reference_um == 2.0
    assert again.wave_um.tolist() == [1.0, 2.0, 3.0] and again.transmission.tolist() == [0.0, 1.0, 0.0]
    assert (tmp_path / "Test_Test.F.csv").exists()


def test_a_curve_is_checked() -> None:
    with pytest.raises(ValueError, match="increase"):
        FilterCurve("x", np.array([2.0, 1.0]), np.array([1.0, 1.0]))
    with pytest.raises(ValueError, match="detector"):
        FilterCurve("x", np.array([1.0, 2.0]), np.array([1.0, 1.0]), detector="eye")


# --- SVO ---


def test_svo_answer_becomes_a_curve_in_micron_with_its_detector() -> None:
    curve = curve_from_votable("Test/Test.F", VOTABLE)
    assert curve.wave_um.tolist() == [1.0, 2.0, 3.0]  # sorted, Angstrom to micron
    assert curve.transmission.tolist() == [0.0, 1.0, 0.0]
    assert curve.detector == "photon" and curve.reference_um == pytest.approx(2.0)
    assert "downloaded" in curve.source and "Test/Test.F" in curve.source


def test_svo_failures_are_filter_not_found() -> None:
    assert fetch_svo_filter("Test/Test.F", get=lambda *a, **k: Answer(200, VOTABLE)).name == "Test/Test.F"
    with pytest.raises(FilterNotFoundError, match="HTTP 500"):
        fetch_svo_filter("x", get=lambda *a, **k: Answer(500, b""))
    with pytest.raises(FilterNotFoundError, match="unreadable"):
        fetch_svo_filter("x", get=lambda *a, **k: Answer(200, b"<html>no such filter</html>"))


# --- ALMA and top hats ---


def test_the_reasons_filter_has_the_stated_spectral_windows() -> None:
    curve = next(c for c in alma_filters() if c.name == "ALMA/ALMA.B6.REASONS")
    frequency = 299792.458 / curve.wave_um  # GHz
    for centre in (243.1, 245.1, 227.2, 230.1):
        assert curve.transmission[np.argmin(abs(frequency - centre))] == 1.0
    assert curve.transmission[np.argmin(abs(frequency - 236.0))] == 0.0  # between the two pairs of windows
    assert curve.transmission[0] == 0.0 and curve.transmission[-1] == 0.0
    assert curve.reference_um == pytest.approx(1266.6, abs=1.0)  # the 1.26 mm of the REASONS fluxes
    assert len(REASONS_B6_WINDOWS) == 4


def test_a_window_gap_stays_a_gap() -> None:
    curve = alma_filter("ALMA/test", [(100.0, 101.0), (102.0, 103.0)], "t")
    frequency = 299792.458 / curve.wave_um
    assert curve.transmission[np.argmin(abs(frequency - 101.5))] == 0.0
    assert curve.transmission[np.argmin(abs(frequency - 100.5))] == 1.0


def test_the_irs_filters_are_top_hats_over_the_stated_ranges() -> None:
    library = load_library()
    for name, (low, high) in {"Spitzer/IRS.13": (8.5, 13.0), "Spitzer/IRS.31": (30.0, 34.0)}.items():
        curve = library[name]
        inside = curve.wave_um[curve.transmission > 0]
        assert inside.min() == pytest.approx(low) and inside.max() == pytest.approx(high)
    assert tophat_filter("t", 1.0, 2.0, "s").reference_um == 1.5


# --- band weights ---


@pytest.mark.parametrize("band", ["WISE.W3", "IRAS.25", "PACS.160", "SPIRE.250", "2MASS.J", "AKARI.L18W"])
def test_a_source_with_the_reference_spectrum_gets_its_own_flux_back(band: str) -> None:
    response = response_for(band)
    spec = load_mapping().spec_for(band)
    assert response is not None and spec is not None
    reference_um = spec.reference_um or load_library()[spec.filter].reference_um
    flux = (response.wave_um / reference_um) ** spec.index * 2.5
    assert response.apply(flux) == pytest.approx(2.5, rel=1e-6)


def test_a_blackbody_reference_spectrum_is_returned_exactly() -> None:
    response = response_for("Spitzer.MIPS24")
    assert response is not None
    flux = response.wave_um**-3 / np.expm1(14387.77 / (response.wave_um * 10000.0))
    flux_at_ref = (23.68**-3) / np.expm1(14387.77 / (23.68 * 10000.0))
    reference = load_library()["Spitzer/MIPS.24mu"].reference_um
    assert reference is not None
    expected = (reference**-3) / np.expm1(14387.77 / (reference * 10000.0))
    assert response.apply(flux) == pytest.approx(expected, rel=1e-6)
    assert flux_at_ref > 0


def test_wise_w3_integrates_a_cold_source_below_its_flux_at_the_reference_wavelength() -> None:
    """The colour correction the WISE tables give, from the filter: a Rayleigh-Jeans-like F_nu ~ nu^2 source
    reads close to its monochromatic flux, while a steeply falling one (Wien side) does not."""
    response = response_for("WISE.W3")
    assert response is not None
    flat = response.apply(np.ones_like(response.wave_um))
    rayleigh = response.apply((response.wave_um / 11.5608) ** -2.0)
    assert 0.8 < flat < 1.0 and rayleigh == pytest.approx(1.0, abs=0.05)  # F_nu ~ nu^2: about unity
    assert flat == pytest.approx(0.9169, abs=0.02)  # the WISE table value for a flat spectrum (divide by it)


def test_a_filter_passing_nothing_is_an_error() -> None:
    dead = FilterCurve("x", np.array([1.0, 2.0]), np.array([0.0, 0.0]))
    with pytest.raises(ValueError, match="passes nothing"):
        band_weights("x", dead, BandSpec("x"))


def test_a_long_curve_is_thinned_and_still_normalised() -> None:
    wave = np.linspace(1.0, 2.0, 5000)
    curve = FilterCurve("x", wave, np.ones(5000), reference_um=1.5)
    response = band_weights("x", curve, BandSpec("x"))
    assert len(response.wave_um) == bands_module.MAX_SAMPLES and response.apply(
        np.ones(400)
    ) == pytest.approx(1.0)


def test_band_names_match_exactly_or_by_pattern_and_unknown_ones_are_missing() -> None:
    assert response_for("ALMA.1.26mm").filter == "ALMA/ALMA.B6.REASONS"  # type: ignore[union-attr]
    assert response_for("ALMA.1.35mm") is not None
    assert response_for("PACS.70um").filter == "Herschel/Pacs.blue"  # type: ignore[union-attr]
    assert missing_bands(["WISE.W1", "Foo.1", "Foo.1", "Bar.2"]) == ["Bar.2", "Foo.1"]
    assert response_for("Foo.1", library={}) is None  # a mapped band whose curve is not in the library


def test_pyphot_agrees_on_the_pivot_wavelength() -> None:
    try:
        reference = pyphot_filter(load_library()["2MASS/2MASS.J"])
    except Exception as error:  # noqa: BLE001 - pyphot may not import on every platform
        pytest.skip(f"pyphot unavailable: {error}")
    response = response_for("2MASS.J")
    assert response is not None
    ours = float(np.sqrt(np.sum(response.weights * response.wave_um**2)))  # photon detector, flat F_nu
    assert ours == pytest.approx(float(reference.lpivot.to("micron").value), rel=0.01)


# --- the photometer ---


def test_points_without_a_filter_are_evaluated_at_their_wavelength() -> None:
    wave = np.array([1.0, 2.0])
    phot = Photometer(wave, np.ones(2), np.ones(2), np.zeros(2, dtype=bool))
    assert phot.evaluate(lambda w: 3.0 * np.asarray(w)).tolist() == [3.0, 6.0]


def test_a_point_with_a_filter_gets_the_band_integrated_model_and_the_model_is_called_once() -> None:
    response = response_for("2MASS.J")
    assert response is not None
    phot = Photometer(
        np.array([1.235, 5.0]), np.ones(2), np.ones(2), np.zeros(2, dtype=bool), [response, None]
    )
    calls = []

    def model(wave: np.ndarray) -> np.ndarray:
        calls.append(len(wave))
        return np.asarray(wave) ** -2.0  # flat F_lambda-ish, steep in F_nu

    values = phot.evaluate(model)
    assert len(calls) == 1
    assert values[1] == pytest.approx(5.0**-2) and values[0] == pytest.approx(
        response.apply(response.wave_um**-2.0)
    )
    assert phot.select(np.array([True, False])).responses == [response]
    assert phot.select(np.array([False, True])).evaluate(model).tolist() == [5.0**-2]


# --- missing filters are reported, and the fit still runs ---


def test_bands_without_filters_are_reported_and_fitted_at_their_wavelength(session) -> None:  # noqa: ANN001
    star = make_star(session)  # its bands ("b0.5", ...) have no filters
    phot = photometer_for(star)
    assert phot.missing_filters and all(b.startswith("b") for b in phot.missing_filters)
    report = fit_star_sed(session, star, grid=GRID)
    assert report.stellar_status == "ok" and report.warnings == list(phot.missing_filters)
    assert "no filter for" in report.stellar_message and phot.missing_filters[0] in report.stellar_message


def test_the_star_detail_and_page_name_the_bands_without_filters(session) -> None:  # noqa: ANN001
    from avalanchedb.dashboard.app import filter_notice
    from avalanchedb.services import missing_filters, star_detail

    star = make_star(session)
    assert missing_filters(star) == sorted({p.band for p in star.photometry if p.wavelength_um >= 0.3})
    detail = star_detail(session, star)
    assert detail["filter_warnings"] == missing_filters(star)
    assert "No filter curve for" in str(filter_notice(detail))
    assert filter_notice({"filter_warnings": []}) is None


def test_the_missing_report_counts_stars_per_unfiltered_band(session) -> None:  # noqa: ANN001
    from avalanchedb.filters.__main__ import missing_report
    from avalanchedb.models import Photometry, Star

    for oid, name in ((1, "HD 1"), (2, "HD 2")):
        star = Star(simbad_oid=oid, main_id=name, ra_deg=0.0, dec_deg=0.0)
        star.photometry = [Photometry(band="WISE.W1", wavelength_um=3.35, flux_jy=1.0, catalog="allwise")]
        star.photometry.append(Photometry(band="Odd.1", wavelength_um=5.0, flux_jy=1.0, catalog="x"))
        if oid == 1:
            star.photometry.append(Photometry(band="Odd.2", wavelength_um=6.0, flux_jy=1.0, catalog="x"))
        session.add(star)
    session.commit()
    assert missing_report(session) == [("Odd.1", 2), ("Odd.2", 1)]
