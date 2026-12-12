import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from avalanchedb.ingest.reasons import ingest_reasons, simbad_name
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError
from avalanchedb.models import Disk, DiskObservation, Photometry, Star


def make_frame() -> pd.DataFrame:
    nan = np.nan
    return pd.DataFrame(
        [
            dict(
                Target="HD105",
                wavelength=1.35,
                Fbelt=1.36,
                Fbelt_1sigdwn=-0.2,
                Fbelt_1sigup=0.3,
                Fstar=nan,
                Fstar_lims=nan,
                R=85.0,
                R_1sigdwn=-2.0,
                R_1sigup=2.5,
                width=30.0,
                width_lims="u",
                width_1sigdwn=nan,
                width_1sigup=nan,
                inc=49.0,
                inc_lims=nan,
                inc_1sigdwn=-2.0,
                inc_1sigup=3.0,
                PA=14.0,
                Lstar=1.2,
                Lstar_1sigdwn=-0.1,
                Lstar_1sigup=0.2,
                Tstar=6000.0,
                Tstar_1sigdwn=-20.0,
                Tstar_1sigup=20.0,
                Rstar=nan,
                d=38.8,
                d_1sigdwn=-0.1,
                d_1sigup=0.1,
                Age=45.0,
                Age_1sigdwn=-4.0,
                Age_1sigup=4.0,
                f=2.8e-4,
                f_1sigdwn=-1e-5,
                f_1sigup=1e-5,
                rbb=37.5,
                rbb_1sigdwn=-2.7,
                rbb_1sigup=6.7,
                Tcold=47.9,
                Tcold_1sigdwn=-2.8,
                Tcold_1sigup=2.8,
                Massmm=0.036,
                Massmm_1sigdwn=-0.005,
                Massmm_1sigup=0.005,
            ),
            dict(
                Target="GJ14", wavelength=1.27, Fbelt=1.8, Fstar=40.0, Fstar_lims="u", inc=64.0, inc_lims="l"
            ),
            dict(Target="NOSUCH1", wavelength=1.3, Fbelt=1.0),
        ]
    )


def fake_resolver(name: str) -> SimbadStar:
    oids = {"HD 105": 1, "GJ 14": 2}
    if name not in oids:
        raise StarNotFoundError(name)
    return SimbadStar(oids[name], f"* {name}", 1.0, -1.0, "Star", "G0", (f"* {name}", name))


def test_simbad_name() -> None:
    assert simbad_name("HD105") == "HD 105"
    assert simbad_name("TWA7") == "TWA 7"
    assert simbad_name("HD 105") == "HD 105"


def test_ingest_stores_disk_photometry_and_star(session) -> None:
    report = ingest_reasons(session, make_frame(), resolver=fake_resolver)
    assert report.stored == ["HD105", "GJ14"]
    assert list(report.failed) == ["NOSUCH1"]

    star = session.scalars(select(Star).where(Star.simbad_oid == 1)).one()
    disk = star.disks[0]
    assert disk.is_primary and disk.component == "cold"
    obs = disk.observations[0]
    assert (obs.regime, obs.instrument, obs.source) == ("mm", "ALMA", "reasons")
    assert obs.wavelength_um == pytest.approx(1350.0)
    assert (obs.radius_au, obs.radius_err_lo_au, obs.radius_err_hi_au) == (85.0, 2.0, 2.5)
    assert (
        disk.dust_temperature_k is None and disk.fractional_luminosity is None
    )  # derived by the code, not read
    assert disk.blackbody_radius_au is None and disk.dust_mass_mearth is None
    assert obs.width_au == 30.0 and obs.width_is_upper_limit and obs.width_err_lo_au is None
    assert (
        obs.inclination_deg == 49.0
        and obs.inclination_err_hi_deg == 3.0
        and not obs.inclination_is_upper_limit
    )
    assert obs.position_angle_deg == 14.0
    assert star.lstar is None and star.tstar is None and star.rstar is None  # fitted by the code, not read

    belt = star.photometry[0]
    assert belt.band == "ALMA.1.35mm" and belt.wavelength_um == pytest.approx(1350.0)
    assert belt.flux_jy == pytest.approx(1.36e-3) and belt.flux_err_jy == pytest.approx(0.25e-3)
    assert len(star.photometry) == 1  # Fstar is NaN


def test_limits_and_unknown_values(session) -> None:
    ingest_reasons(session, make_frame(), resolver=fake_resolver)
    star = session.scalars(select(Star).where(Star.simbad_oid == 2)).one()
    obs = star.disks[0].observations[0]
    assert obs.inclination_deg == 64.0 and obs.inclination_is_lower_limit
    star_flux = next(p for p in star.photometry if p.band.startswith("ALMA.star"))
    assert star_flux.is_upper_limit and star_flux.flux_jy == pytest.approx(40e-6)


def test_reingest_does_not_duplicate(session) -> None:
    for _ in range(2):
        ingest_reasons(session, make_frame(), resolver=fake_resolver)
    assert len(session.scalars(select(Disk)).all()) == 2
    assert len(session.scalars(select(DiskObservation)).all()) == 2
    assert len(session.scalars(select(Photometry)).all()) == 3


def test_upper_limits_on_aspect_ratio_and_inclination(session) -> None:
    row = make_frame().iloc[0].copy()
    row["h"], row["h_lims"], row["h_1sigdwn"], row["h_1sigup"] = 0.2, "u", np.nan, np.nan
    row["inc_lims"] = "u"
    frame = pd.DataFrame([row])
    ingest_reasons(session, frame, resolver=fake_resolver)
    obs = session.scalars(select(DiskObservation)).one()
    assert obs.aspect_ratio == 0.2 and obs.aspect_ratio_is_upper_limit
    assert obs.inclination_deg == 49.0 and obs.inclination_is_upper_limit
    assert obs.inclination_err_lo_deg is None


def test_inclination_lower_limit_and_position_angle_errors(session) -> None:
    row = make_frame().iloc[0].copy()
    row["inc_lims"] = "l"
    row["PA_1sigdwn"], row["PA_1sigup"] = -3.0, 4.0
    ingest_reasons(session, pd.DataFrame([row]), resolver=fake_resolver)
    obs = session.scalars(select(DiskObservation)).one()
    assert obs.inclination_deg == 49.0 and obs.inclination_is_lower_limit
    assert not obs.inclination_is_upper_limit and obs.inclination_err_hi_deg is None
    assert (obs.position_angle_err_lo_deg, obs.position_angle_err_hi_deg) == (3.0, 4.0)


def test_reasons_sets_disk_orientation(session) -> None:
    ingest_reasons(session, make_frame(), resolver=fake_resolver)
    disk = session.scalars(select(Star).where(Star.simbad_oid == 1)).one().disks[0]
    assert disk.inclination_deg == 49.0 and disk.position_angle_deg == 14.0
    lower = session.scalars(select(Star).where(Star.simbad_oid == 2)).one().disks[0]
    assert lower.inclination_deg == 64.0 and lower.inclination_is_lower_limit
