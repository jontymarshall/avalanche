from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from stardb.db import find_star_by_name, wide_measurements_table
from stardb.models import Alias, Disk, Measurement, Photometry, Star, normalize_name


def make_star(oid: int = 1, main_id: str = "HD 10647") -> Star:
    return Star(simbad_oid=oid, main_id=main_id, ra_deg=25.62, dec_deg=-53.74, spectral_type="F9V")


def test_normalize_name() -> None:
    assert normalize_name("  hd   10647 ") == "HD 10647"


def test_find_star_by_any_alias(session) -> None:
    star = make_star()
    star.aliases = [Alias("HD 10647"), Alias("q1 Eri"), Alias("HIP 7978")]
    session.add(star)
    session.commit()

    assert find_star_by_name(session, "q1  eri") == star
    assert find_star_by_name(session, "hip 7978") == star
    assert find_star_by_name(session, "Vega") is None


def test_alias_is_unique_across_stars(session) -> None:
    first, second = make_star(1, "HD 10647"), make_star(2, "HD 38858")
    first.aliases = [Alias("HD 10647")]
    second.aliases = [Alias("hd 10647")]
    session.add_all([first, second])
    with pytest.raises(IntegrityError):
        session.commit()


def test_simbad_oid_is_unique(session) -> None:
    session.add_all([make_star(1, "A"), make_star(1, "B")])
    with pytest.raises(IntegrityError):
        session.commit()


def test_measurement_unique_per_parameter_and_catalog(session) -> None:
    star = make_star()
    star.measurements = [
        Measurement(parameter="parallax", value=57.6, catalog="gaia_dr3"),
        Measurement(parameter="parallax", value=57.4, catalog="hipparcos"),  # other catalog: allowed
    ]
    session.add(star)
    session.commit()

    session.add(Measurement(star_id=star.id, parameter="parallax", value=1.0, catalog="gaia_dr3"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_star_cascades_to_children(session) -> None:
    star = make_star()
    star.aliases = [Alias("HD 10647")]
    star.measurements = [Measurement(parameter="parallax", value=57.6, catalog="gaia_dr3")]
    star.photometry = [
        Photometry(band="WISE.W4", wavelength_um=22.09, flux_jy=0.11, catalog="allwise"),
    ]
    star.disks = [Disk(method="sed_fit", fractional_luminosity=3e-4, dust_temperature_k=50.0)]
    session.add(star)
    session.commit()

    session.delete(star)
    session.commit()
    for table in (Alias, Measurement, Photometry, Disk):
        assert session.scalar(select(func.count()).select_from(table)) == 0


def test_wide_table_pivots_and_keeps_latest_value(session) -> None:
    now = datetime.now(UTC)
    with_data, without_data = make_star(1, "HD 10647"), make_star(2, "HD 38858")
    with_data.measurements = [
        Measurement(
            parameter="parallax", value=57.0, catalog="hipparcos", fetched_at=now - timedelta(days=1)
        ),
        Measurement(parameter="parallax", value=57.6, catalog="gaia_dr3", fetched_at=now),
        Measurement(parameter="teff_gspphot", value=6100.0, catalog="gaia_dr3", fetched_at=now),
    ]
    session.add_all([with_data, without_data])
    session.commit()

    wide = wide_measurements_table(session)

    assert len(wide) == 2  # stars without measurements are kept
    assert wide.loc[with_data.id, "parallax"] == 57.6
    assert wide.loc[with_data.id, "teff_gspphot"] == 6100.0
    assert wide.loc[without_data.id, "main_id"] == "HD 38858"


def test_wide_table_empty_database(session) -> None:
    assert wide_measurements_table(session).empty
