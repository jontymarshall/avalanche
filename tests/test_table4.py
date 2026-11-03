"""The SED fit against Table 4 of Lovell et al. (2021, arXiv:2106.05975): photometry of q1 Eri (HD 10647).

The paper fits the same star with a stellar photosphere and two modified blackbodies. It states
Teff = 6100 +- 100 K, L = 1.55 Lsun, R = 1.11 Rsun, and a photosphere flux of 99 uJy at 856 micron and about
46 uJy at 1.25 mm. These tests fit Table 4 with our code and compare. They need the PHOENIX cache
(`data/phoenix_grid.npz`, not in git) and are skipped without it.

Left out of the table below: the Stromgren colour indices, Hp (no zero point), the I-band entry (8.757 mag,
nearly 4 mag fainter than the neighbouring bands: an error in the paper's table) and the "inner" ALMA fluxes,
which belong to the inner region only.
"""

import numpy as np
import pytest
from sqlalchemy import select

from stardb.ingest.vizier import tycho2_to_johnson
from stardb.models import Photometry, SedFit, Star
from stardb.sed.fit import fit_star_sed
from stardb.sed.phoenix import CACHE_PATH, load_grid
from stardb.sed.stellar import _model_flux

pytestmark = pytest.mark.skipif(
    not CACHE_PATH.exists(), reason="needs the PHOENIX cache data/phoenix_grid.npz"
)

DISTANCE_PC = 17.3488  # Gaia DR3
ZERO_POINT_JY = {
    "Johnson.B": 4130.0,
    "Johnson.V": 3781.0,
    "Gaia.BP": 3552.0,
    "Gaia.G": 3296.0,
    "Gaia.RP": 2555.0,
    "2MASS.J": 1594.0,
    "2MASS.H": 1024.0,
    "2MASS.Ks": 666.7,
    "WISE.W1": 309.540,
    "WISE.W2": 171.787,
    "WISE.W3": 31.674,
    "WISE.W4": 8.363,
}  # fmt: skip  (config/catalogs.yaml)
BAND_TO_JY = {"Jy": 1.0, "mJy": 1e-3}
_BT, _VT = tycho2_to_johnson({"BTmag": 6.164, "VTmag": 5.581}).values()

# (band, wavelength in micron, value, error, unit or "mag", catalog, upper limit)
TABLE4 = [
    (
        "Johnson.B",
        0.420,
        _BT,
        0.014,
        "mag",
        "tycho2",
        False,
    ),  # Tycho-2 BT and VT, transformed as in the pipeline
    ("Johnson.V", 0.532, _VT, 0.009, "mag", "tycho2", False),
    ("Gaia.BP", 0.513, 5.6770, 0.0017, "mag", "gaia_dr2", False),
    ("Gaia.G", 0.642, 5.3550, 0.0013, "mag", "gaia_dr2", False),
    ("Gaia.RP", 0.780, 4.9660, 0.0022, "mag", "gaia_dr2", False),
    ("Johnson.V", 0.550, 5.540, 0.019, "mag", "mermilliod", False),
    ("2MASS.J", 1.24, 4.79, 0.23, "mag", "twomass", False),
    ("2MASS.H", 1.65, 4.40, 0.23, "mag", "twomass", False),
    ("2MASS.Ks", 2.16, 4.34, 0.28, "mag", "twomass", False),
    ("WISE.W1", 3.38, 4.17, 0.38, "mag", "allwise", False),
    ("WISE.W2", 4.63, 3.91, 0.22, "mag", "allwise", False),
    ("AKARI.S9W", 8.98, 1.151, 0.019, "Jy", "akari_irc", False),
    ("IRAS.12", 11.2, 0.82, 0.06, "Jy", "iras_psc", False),
    ("WISE.W3", 12.3, 4.22, 0.014, "mag", "allwise", False),
    ("AKARI.L18W", 19.2, 0.312, 0.039, "Jy", "akari_irc", False),
    ("WISE.W4", 22.3, 3.954, 0.021, "mag", "allwise", False),
    ("IRAS.25", 23.3, 0.34, 0.04, "Jy", "iras_psc", False),
    ("Spitzer.MIPS24", 23.7, 196.20, 0.08, "mJy", "paper_table4", False),
    ("IRAS.60", 59.4, 0.85, 0.11, "Jy", "iras_psc", False),
    ("PACS.70", 71.2, 0.961, 0.010, "Jy", "paper_table4", False),
    ("Spitzer.MIPS70", 71.4, 1035, 6, "mJy", "paper_table4", False),
    ("IRAS.100", 100.0, 1.08, 0.0, "Jy", "iras_psc", True),
    ("PACS.100", 101.0, 0.925, 0.008, "Jy", "paper_table4", False),
    ("PACS.160", 164.0, 0.651, 0.018, "Jy", "paper_table4", False),
    ("SPIRE.250", 249.0, 0.312, 0.026, "Jy", "paper_table4", False),
    ("SPIRE.350", 350.0, 0.1421, 0.0038, "Jy", "paper_table4", False),
    ("SCUBA-2.450um", 447.0, 1701, 0.0, "mJy", "paper_table4", True),
    ("SPIRE.500", 504.0, 0.0674, 0.0035, "Jy", "paper_table4", False),
    ("SCUBA-2.850um", 845.0, 20.1, 2.7, "mJy", "paper_table4", False),
    ("ATCA.6.76mm", 6760.0, 0.093, 0.017, "mJy", "paper_table4", False),  # no filter: expected to be reported
    ("ALMA.B7.856um", 856.0, 13.2, 1.3, "mJy", "paper_table4", False),
    ("ALMA.1.25mm", 1250.0, 5.3, 0.6, "mJy", "paper_table4", False),
]


def table4_star() -> Star:
    star = Star(simbad_oid=1, main_id="* q01 Eri", ra_deg=0.0, dec_deg=0.0, distance_pc=DISTANCE_PC)
    star.distance_err_lo_pc = star.distance_err_hi_pc = 0.014
    for band, wavelength, value, error, unit, catalog, limit in TABLE4:
        if unit == "mag":
            flux = ZERO_POINT_JY[band] * 10 ** (-0.4 * value)
            flux_err = flux * 0.4 * np.log(10) * error
            extra = {"magnitude": value, "magnitude_err": error}
        else:
            flux, flux_err = value * BAND_TO_JY[unit], (None if limit else error * BAND_TO_JY[unit])
            extra = {}
        star.photometry.append(
            Photometry(band=band, wavelength_um=wavelength, flux_jy=flux, flux_err_jy=flux_err,
                       is_upper_limit=limit, catalog=catalog, **extra)
        )  # fmt: skip
    return star


@pytest.fixture(scope="module")
def fitted(tmp_path_factory):  # noqa: ANN001, ANN201
    from stardb.db import init_db, make_engine, make_session_factory

    engine = make_engine(f"sqlite:///{tmp_path_factory.mktemp('table4') / 't4.sqlite'}")
    init_db(engine)
    with make_session_factory(engine)() as session:
        star = table4_star()
        session.add(star)
        session.commit()
        grid = load_grid()
        report = fit_star_sed(session, star, grid=grid)
        session.commit()
        fits = {(f.kind, f.component): f for f in session.scalars(select(SedFit))}
        yield star, report, fits, grid


def test_the_photosphere_agrees_with_the_paper(fitted) -> None:  # noqa: ANN001
    star, report, _fits, _grid = fitted
    assert report.stellar_status == "ok"
    assert star.tstar == pytest.approx(6100.0, abs=200.0)  # paper: 6100 +- 100 K
    assert star.lstar == pytest.approx(1.55, rel=0.05)
    assert star.rstar == pytest.approx(1.11, rel=0.08)  # Teff and R trade off; L is the well-determined one


def test_the_photosphere_at_millimetre_wavelengths_agrees_with_the_paper(fitted) -> None:  # noqa: ANN001
    star, _report, _fits, grid = fitted
    wave = np.array([856.0, 1250.0])
    flux = _model_flux(grid, wave, star.tstar, star.rstar, star.distance_pc, star.logg, star.feh, 0.0) * 1e6
    assert flux[0] == pytest.approx(99.0, rel=0.1) and flux[1] == pytest.approx(46.0, rel=0.1)  # micro-Jy


def test_the_disk_fits_run_and_the_missing_centimetre_filter_is_reported(fitted) -> None:  # noqa: ANN001
    _star, report, fits, _grid = fitted
    assert report.disk_status["free"] == "ok" and report.disk_status["assumed_radius"] == "ok"
    assert report.warnings == ["ATCA.6.76mm"]
    free = fits["free", "cold"]
    assert 40.0 < free.temperature_k < 80.0 and free.chi2 / free.dof < 3.0
    dust = fits["assumed_radius", "cold"]
    assert dust.model == "artefact" and dust.chi2 / dust.dof < 6.0
    assert -4.5 < dust.size_exponent < -3.0 and dust.dust_mass_mearth == pytest.approx(0.02, rel=0.5)
