import json

import numpy as np
import pytest
from test_sed import GRID, make_star

from avalanchedb.models import Photometry, Star
from avalanchedb.sed.curves import WAVE_UM, sed_curves
from avalanchedb.sed.fit import fit_star_sed


def flux_at(curve: list[float], wave_um: float) -> float:
    return float(np.interp(np.log(wave_um), np.log(WAVE_UM), curve))


def test_curves_reproduce_the_fitted_disk(session) -> None:  # noqa: ANN001
    star = make_star(session)
    fit_star_sed(session, star, grid=GRID)
    session.commit()
    curves = sed_curves(session, star, GRID)
    assert curves is not None and set(curves["fits"]) == {"free", "assumed_radius"}
    json.dumps(curves, allow_nan=False)  # plain data: serialisable as it is

    # the synthetic star plus a 50 K disk: the free-fit total passes through the 100 and 850 micron points
    data = {round(p["wavelength_um"]): p["flux_jy"] for p in curves["points"]}
    free = curves["fits"]["free"]
    for wave in (100.0, 850.0):
        assert flux_at(free["total_jy"], wave) == pytest.approx(data[round(wave)], rel=0.1)
    assert free["cold"] is not None and flux_at(free["cold"], 2.0) == 0.0  # the disk starts at 4 micron
    assert flux_at(curves["star_jy"], 0.55) == pytest.approx(
        flux_at(free["total_jy"], 0.55), rel=1e-3
    )  # the disk adds nothing at visible wavelengths


def test_points_say_whether_the_fit_used_them(session) -> None:  # noqa: ANN001
    star = make_star(session)
    star.photometry.append(  # a star-only ALMA point is never used by the fit
        Photometry(band="ALMA.star.1.26mm", wavelength_um=1260.0, flux_jy=4e-5, catalog="reasons")
    )
    session.commit()
    fit_star_sed(session, star, grid=GRID)
    session.commit()
    points = {p["band"]: p for p in sed_curves(session, star, GRID)["points"]}
    assert points["ALMA.star.1.26mm"]["used"] is False
    assert all(p["used"] for band, p in points.items() if band != "ALMA.star.1.26mm")
    assert all(p["corrected_jy"] == p["flux_jy"] and p["correction"] == 1.0 for p in points.values())


def test_wise_points_carry_their_colour_correction(session) -> None:  # noqa: ANN001
    star = make_star(session)
    star.photometry.append(
        Photometry(band="WISE.W3", wavelength_um=11.56, flux_jy=0.05, flux_err_jy=0.003, catalog="allwise")
    )
    session.commit()
    fit_star_sed(session, star, grid=GRID)
    session.commit()
    w3 = next(p for p in sed_curves(session, star, GRID)["points"] if p["band"] == "WISE.W3")
    assert w3["used"] and w3["correction"] != 1.0
    assert w3["corrected_jy"] == pytest.approx(w3["flux_jy"] / w3["correction"])


def test_no_curves_without_a_stellar_fit(session) -> None:  # noqa: ANN001
    star = Star(simbad_oid=5, main_id="HD 5", ra_deg=0.0, dec_deg=0.0)
    session.add(star)
    session.commit()
    assert sed_curves(session, star, GRID) is None
