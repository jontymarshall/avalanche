import numpy as np
import pytest
from sqlalchemy import select

from avalanchedb.filters.bands import missing_bands, response_for
from avalanchedb.ingest import irs, papers, stored_sources
from avalanchedb.models import Alias, Photometry, Star
from avalanchedb.sed.fit import fit_photometry_rows

TABLE = """\\AORKEY   = 16029952          / Observation request ID
\\OBJECT   = 'HD10647'         / Object name specified by observer
\\CAMPAIGN = 'IRSX005800'      / Spitzer campaign ID
|order|wavelength|flux_density |error      |bit-flag|
|int  |real      |real         |real       |int     |
|     |microns   |Jy           |Jy         |        |
 1 6.0 2.0 0.04 0
 1 6.1 2.1 0.04 0
 1 6.2 2.2 0.04 0
 1 6.3 9.9 0.04 256
 2 10.0 1.0 0.02 0
 2 10.1 1.0 0.02 0
 2 10.2 1.0 0.02 0
 2 10.3 1.0 0.02 0
"""


class Reply:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        return None


def spectrum() -> irs.Spectrum:
    return irs.parse_table(TABLE, source="https://example.org/merge.tbl")


# --- reading and binning ---


def test_the_table_is_read_with_its_target_and_flagged_points_dropped() -> None:
    result = spectrum()
    assert result.target == "HD10647" and result.campaign == "IRSX005800"
    assert result.wave_um.tolist() == [
        6.0,
        6.1,
        6.2,
        10.0,
        10.1,
        10.2,
        10.3,
    ]  # the flagged 9.9 Jy point is gone
    assert result.flux_jy[0] == 2.0 and result.error_jy[0] == 0.04


def test_a_table_without_points_is_an_error() -> None:
    with pytest.raises(irs.SpectrumNotFoundError):
        irs.parse_table("\\OBJECT = 'x'\n|order|wavelength|\n")


def test_bins_hold_the_weighted_mean_and_never_a_falsely_small_error() -> None:
    bins = irs.bin_spectrum(spectrum(), n_bins=2, low_um=5.5, high_um=11.0)
    assert [b.n_points for b in bins] == [3, 4]
    flat = bins[1]
    assert flat.flux_jy == pytest.approx(1.0) and flat.wave_um == pytest.approx(10.15)
    assert flat.error_jy == pytest.approx(0.02 / 2.0)  # the points agree: the propagated error
    ragged = bins[0]
    assert ragged.flux_jy == pytest.approx(2.1)
    scatter = np.std([2.0, 2.1, 2.2], ddof=1) / np.sqrt(3)
    assert ragged.error_jy == pytest.approx(scatter) and scatter > 0.04 / np.sqrt(3)  # the scatter wins


def test_a_bin_with_too_few_points_is_left_out() -> None:
    assert irs.bin_spectrum(spectrum(), n_bins=1, low_um=9.0, high_um=11.0)[0].n_points == 4
    assert irs.bin_spectrum(spectrum(), n_bins=1, low_um=6.05, high_um=6.5) == []  # two points are too few


def test_rows_are_valid_paper_csv_rows(tmp_path) -> None:  # noqa: ANN001
    bins = irs.bin_spectrum(spectrum(), n_bins=2, low_um=5.5, high_um=11.0)
    path = tmp_path / "IRSA-IRS-Enhanced.csv"
    irs.write_csv(path, irs.rows_for("HD 10647", bins, spectrum()))
    rows, problems = papers.read_paper_csv(path)
    assert problems == [] and len(rows) == 2
    assert rows[0].parameter == "flux" and rows[0].unit == "Jy" and rows[0].instrument == "IRS"
    assert rows[0].label == "HD 10647" and rows[0].regime == "thermal_ir"


# --- finding the spectrum at IRSA (network faked) ---


RECORDS = (
    "object,campname,heritagefilename,xtable,ra,dec\n"
    'FAR,IRSX1,/a,"<a href=""/data/far.tbl"">t</a>",25.70,-53.74\n'
    'HD10647,IRSX005800,/b,"<a href=""/data/IRS/IRSX005800/merge.tbl"">t</a>",25.6225,-53.7411\n'
)


def test_the_nearest_record_is_chosen_and_its_table_address_read() -> None:
    asked = []

    def get(url: str, params: dict, timeout: int) -> Reply:
        asked.append((url, params["QUERY"]))
        return Reply(RECORDS)

    record = irs.find_spectrum(25.6221, -53.7408, get=get)
    assert record is not None and record["object"] == "HD10647"
    assert "irs_enhv211" in asked[0][1] and asked[0][0].endswith("/TAP/sync")
    assert irs.table_url(record) == "https://irsa.ipac.caltech.edu/data/IRS/IRSX005800/merge.tbl"
    assert (
        irs.find_spectrum(
            0.0, 0.0, get=lambda *a, **k: Reply("object,campname,heritagefilename,xtable,ra,dec\n")
        )
        is None
    )


def test_the_spectrum_is_fetched_from_the_record_address() -> None:
    urls = []

    def get(url: str, timeout: int) -> Reply:
        urls.append(url)
        return Reply(TABLE)

    record = {"xtable": '<a href="/data/x/merge.tbl">t</a>'}
    result = irs.fetch_spectrum(record, get=get)
    assert urls == ["https://irsa.ipac.caltech.edu/data/x/merge.tbl"] and result.source == urls[0]


# --- bands that need no filter, and the committed data ---


def test_spectrum_bins_and_radio_points_need_no_filter_but_unknown_bands_are_still_reported() -> None:
    assert missing_bands(["IRS.9.949um", "ATCA.6760um", "VLA.9000um", "Foo.1", "ATCA.6.76mm"]) == [
        "ATCA.6.76mm",
        "Foo.1",
    ]
    assert response_for("IRS.9.949um") is None  # compared with the model at its wavelength
    assert response_for("SPIRE.504um").filter == "Herschel/SPIRE.PLW"  # type: ignore[union-attr]
    assert response_for("ALMA.B7.856um").filter == "ALMA/ALMA.B7"  # type: ignore[union-attr]


def test_the_committed_irs_spectrum_of_hd_10647_is_sensible() -> None:
    rows, problems = papers.read_paper_csv(papers.CURATED_DIR / f"{irs.BIBCODE}.csv")
    assert problems == [] and {row.label for row in rows} == {"HD 10647"}
    flux = [row.value for row in sorted(rows, key=lambda r: r.wavelength_um)]
    assert 10 <= len(flux) <= irs.DEFAULT_BINS and all(f > 0 for f in flux)
    assert flux[0] > flux[5] > flux[10]  # the photosphere falls steeply across 5-20 micron
    assert all(missing_bands([f"IRS.{row.wavelength_um:g}um"]) == [] for row in rows)


def test_the_committed_lovell_rows_load_and_name_their_bands(session) -> None:  # noqa: ANN001
    star = Star(simbad_oid=1, main_id="* q01 Eri", ra_deg=0.0, dec_deg=0.0)
    star.aliases.append(Alias(name="HD 10647"))
    session.add(star)
    session.flush()
    applied = stored_sources.apply_paper_csvs(session, star)
    assert "2021MNRAS.506.1978L" in applied and irs.BIBCODE in applied
    bands = {p.band for p in session.scalars(select(Photometry))}
    assert {"ALMA.B7.856um", "ATCA.6760um", "SPIRE.504um", "IRS.5.686um"} <= bands
    assert missing_bands(bands) == []


# --- the IRS band averages of Chen et al. are the same data ---


def photometry_star(*bands: str) -> Star:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=0.0, dec_deg=0.0)
    for index, band in enumerate(bands):
        star.photometry.append(
            Photometry(band=band, wavelength_um=10.0 + index, flux_jy=1.0, flux_err_jy=0.1, catalog="x")
        )
    return star


def test_the_band_averages_are_dropped_only_where_the_binned_spectrum_is_present() -> None:
    with_spectrum = fit_photometry_rows(
        photometry_star("Spitzer.IRS13", "Spitzer.IRS31", "IRS.9.9um", "WISE.W3")
    )
    assert [p.band for p in with_spectrum] == ["IRS.9.9um", "WISE.W3"]
    without = fit_photometry_rows(photometry_star("Spitzer.IRS13", "Spitzer.IRS31", "WISE.W3"))
    assert [p.band for p in without] == ["Spitzer.IRS13", "Spitzer.IRS31", "WISE.W3"]
