from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from avalanchedb.db import find_star_by_name, update_disk_orientation, wide_table
from avalanchedb.models import (
    Alias,
    CatalogFetch,
    Disk,
    DiskObservation,
    Measurement,
    Photometry,
    SedFit,
    Star,
    normalize_name,
)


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


def test_fetch_records_no_match(session) -> None:
    star = make_star()
    star.fetches = [CatalogFetch(catalog="akari_irc", status="no_match", n_candidates=0)]
    session.add(star)
    session.commit()

    assert session.scalars(select(CatalogFetch)).one().status == "no_match"


def test_deleting_fetch_removes_its_rows_only(session) -> None:
    star = make_star()
    fetch = CatalogFetch(
        catalog="allwise", status="matched", source_id="J014229.88-534427.0", separation_arcsec=0.3
    )
    star.fetches = [fetch]
    star.photometry = [
        Photometry(band="WISE.W4", wavelength_um=22.09, flux_jy=0.11, catalog="allwise", fetch=fetch)
    ]
    star.measurements = [Measurement(parameter="lum_star", value=1.5, unit="Lsun", catalog="derived")]
    session.add(star)
    session.commit()

    session.delete(fetch)
    session.commit()

    assert session.scalar(select(func.count()).select_from(Photometry)) == 0
    assert session.scalar(select(func.count()).select_from(Measurement)) == 1  # not from a fetch: kept


def test_one_fetch_per_star_and_catalog(session) -> None:
    star = make_star()
    star.fetches = [
        CatalogFetch(catalog="allwise", status="matched"),
        CatalogFetch(catalog="allwise", status="error"),
    ]
    session.add(star)
    with pytest.raises(IntegrityError):
        session.commit()


def test_only_one_primary_disk_per_star(session) -> None:
    star = make_star()
    star.disks = [
        Disk(method="sed_fit", component="warm", is_primary=True),
        Disk(method="sed_fit", component="cold", is_primary=False),
    ]
    session.add(star)
    session.commit()  # one primary + one non-primary is fine

    session.add(Disk(star_id=star.id, method="literature", is_primary=True))
    with pytest.raises(IntegrityError):
        session.commit()


def test_wide_table_prefers_catalog_priority_over_recency(session) -> None:
    now = datetime.now(UTC)
    with_data, without_data = make_star(1, "HD 10647"), make_star(2, "HD 38858")
    with_data.measurements = [
        Measurement(parameter="parallax", value=57.6, catalog="gaia_dr3", fetched_at=now - timedelta(days=1)),
        Measurement(parameter="parallax", value=57.0, catalog="hipparcos", fetched_at=now),
        Measurement(parameter="teff", value=6100.0, catalog="unlisted_a", fetched_at=now - timedelta(days=1)),
        Measurement(parameter="teff", value=6150.0, catalog="unlisted_b", fetched_at=now),
    ]
    session.add_all([with_data, without_data])
    session.commit()

    wide = wide_table(session, catalog_priority=["gaia_dr3", "hipparcos"])

    assert len(wide) == 2  # stars without measurements are kept
    assert wide.loc[with_data.id, "parallax"] == 57.6  # Gaia wins although Hipparcos is newer
    assert wide.loc[with_data.id, "teff"] == 6150.0  # neither listed: most recent wins
    assert wide.loc[without_data.id, "main_id"] == "HD 38858"


def test_wide_table_includes_primary_disk_only(session) -> None:
    star = make_star()
    star.disks = [
        Disk(method="sed_fit", component="cold", fractional_luminosity=3e-4, is_primary=True),
        Disk(method="sed_fit", component="warm", fractional_luminosity=1e-5),
    ]
    session.add(star)
    session.commit()

    wide = wide_table(session, catalog_priority=[])

    assert wide.loc[star.id, "disk_component"] == "cold"
    assert wide.loc[star.id, "disk_fractional_luminosity"] == 3e-4


def test_fitted_disk_values_come_from_the_fit_when_the_primary_disk_is_literature(session) -> None:
    """REASONS and SONS stars have a literature primary disk with no fitted values; the fit fills them."""
    star = make_star()
    star.disks = [
        Disk(method="literature", component="cold", inclination_deg=49.0, is_primary=True),
        Disk(method="sed_fit", component="cold", fractional_luminosity=3e-4, dust_temperature_k=55.0),
    ]
    session.add(star)
    session.commit()

    wide = wide_table(session, catalog_priority=[])

    assert wide.loc[star.id, "disk_method"] == "literature"  # the primary disk is still the one described
    assert wide.loc[star.id, "disk_inclination_deg"] == 49.0
    assert wide.loc[star.id, "disk_fractional_luminosity"] == 3e-4  # but the fitted values are the fit's
    assert wide.loc[star.id, "disk_dust_temperature_k"] == 55.0


def test_wide_table_empty_database(session) -> None:
    assert wide_table(session).empty


def test_wide_table_includes_star_parameters_and_astrometry(session) -> None:
    star = make_star()
    star.parallax_mas, star.parallax_source = 57.6, "gaia_dr3"
    star.parallax_err_lo_mas = star.parallax_err_hi_mas = 0.03
    star.distance_pc, star.distance_err_lo_pc, star.distance_err_hi_pc = 17.36, 0.009, 0.011
    star.pm_ra_masyr = 166.0
    star.pm_ra_err_lo_masyr = star.pm_ra_err_hi_masyr = 0.02
    star.lstar, star.lstar_err_lo, star.lstar_err_hi = 1.55, 0.04, 0.06
    star.tstar, star.tstar_err_lo, star.tstar_err_hi = 6150.0, 50.0, 70.0
    session.add(star)
    session.commit()

    row = wide_table(session, catalog_priority=[]).loc[star.id]

    assert row["parallax_source"] == "gaia_dr3"
    assert row["distance_pc"] == 17.36
    assert row["pm_ra_err_hi_masyr"] == 0.02
    assert (row["lstar_err_lo"], row["lstar_err_hi"]) == (0.04, 0.06)
    assert row["distance_err_hi_pc"] == 0.011
    assert row["tstar"] == 6150.0


def test_disk_uncertainties(session) -> None:
    star = make_star()
    star.disks = [
        Disk(
            method="sed_fit",
            is_primary=True,
            dust_temperature_k=50.0,
            dust_temperature_err_lo_k=4.0,
            dust_temperature_err_hi_k=6.0,
            blackbody_radius_au=40.0,
            blackbody_radius_err_lo_au=6.0,
            blackbody_radius_err_hi_au=10.0,
            fractional_luminosity=3e-4,
            fractional_luminosity_err_lo=2e-5,
            fractional_luminosity_err_hi=3e-5,
        )
    ]
    session.add(star)
    session.commit()

    row = wide_table(session, catalog_priority=[]).loc[star.id]

    assert (row["disk_dust_temperature_err_lo_k"], row["disk_dust_temperature_err_hi_k"]) == (4.0, 6.0)
    assert row["disk_blackbody_radius_err_hi_au"] == 10.0
    assert row["disk_fractional_luminosity_err_hi"] == 3e-5


def make_disk_with_observations(session, observations: list[DiskObservation]) -> Star:
    star = make_star()
    star.disks = [Disk(method="literature", is_primary=True, observations=observations)]
    session.add(star)
    session.commit()
    return star


def test_wide_table_has_one_column_set_per_regime(session) -> None:
    star = make_disk_with_observations(
        session,
        [
            DiskObservation(regime="mm", source="reasons", instrument="ALMA", radius_au=85.0, width_au=30.0),
            DiskObservation(regime="far_ir", source="dunes", instrument="PACS", radius_au=120.0),
            DiskObservation(
                regime="scattered_light",
                source="sphere",
                peak_radius_au=90.0,
                inner_slope=5.0,
                outer_slope=-3.0,
            ),
        ],
    )
    row = wide_table(session, catalog_priority=[]).loc[star.id]
    assert (row["disk_mm_radius_au"], row["disk_far_ir_radius_au"]) == (85.0, 120.0)
    assert row["disk_scattered_light_peak_radius_au"] == 90.0
    assert (row["disk_scattered_light_inner_slope"], row["disk_scattered_light_outer_slope"]) == (5.0, -3.0)
    assert pd.isna(
        row["disk_scattered_light_radius_au"]
    )  # scattered light has no width/radius from a belt fit


def test_best_observation_follows_priority_then_adopted_flag(session) -> None:
    star = make_disk_with_observations(
        session,
        [
            DiskObservation(regime="mm", source="sons", radius_au=100.0),
            DiskObservation(regime="mm", source="reasons", radius_au=85.0),
        ],
    )
    assert wide_table(session, catalog_priority=["reasons", "sons"]).loc[star.id, "disk_mm_radius_au"] == 85.0
    assert (
        wide_table(session, catalog_priority=["sons", "reasons"]).loc[star.id, "disk_mm_radius_au"] == 100.0
    )

    reasons = next(o for o in star.disks[0].observations if o.source == "reasons")
    reasons.is_adopted = True  # manual override beats the ranking
    session.commit()
    assert wide_table(session, catalog_priority=["sons", "reasons"]).loc[star.id, "disk_mm_radius_au"] == 85.0


def test_only_one_adopted_observation_per_regime(session) -> None:
    with pytest.raises(IntegrityError):
        make_disk_with_observations(
            session,
            [
                DiskObservation(regime="mm", source="a", is_adopted=True),
                DiskObservation(regime="mm", source="b", is_adopted=True),
            ],
        )


def test_deleting_a_disk_deletes_its_observations(session) -> None:
    star = make_disk_with_observations(session, [DiskObservation(regime="mm", source="a")])
    session.delete(star.disks[0])
    session.commit()
    assert session.scalars(select(DiskObservation)).all() == []


def test_disk_orientation_prefers_mm_then_scattered_light(session) -> None:
    star = make_disk_with_observations(
        session,
        [
            DiskObservation(
                regime="scattered_light", source="sphere", inclination_deg=80.0, position_angle_deg=10.0
            ),
            DiskObservation(regime="mm", source="reasons", inclination_deg=70.0, inclination_err_lo_deg=2.0),
        ],
    )
    disk = star.disks[0]
    update_disk_orientation(disk, catalog_priority=[])
    # inclination from mm; the mm row has no position angle, so that comes from scattered light
    assert (disk.inclination_deg, disk.inclination_err_lo_deg) == (70.0, 2.0)
    assert disk.position_angle_deg == 10.0


def test_disk_orientation_carries_limit_flags_and_clears(session) -> None:
    star = make_disk_with_observations(
        session,
        [DiskObservation(regime="mm", source="a", inclination_deg=60.0, inclination_is_lower_limit=True)],
    )
    disk = star.disks[0]
    update_disk_orientation(disk, catalog_priority=[])
    assert disk.inclination_deg == 60.0 and disk.inclination_is_lower_limit
    disk.observations.clear()
    update_disk_orientation(disk, catalog_priority=[])
    assert disk.inclination_deg is None and not disk.inclination_is_lower_limit


def test_disk_orientation_uses_source_priority_within_regime(session) -> None:
    star = make_disk_with_observations(
        session,
        [
            DiskObservation(regime="mm", source="sons", inclination_deg=50.0),
            DiskObservation(regime="mm", source="reasons", inclination_deg=55.0),
        ],
    )
    update_disk_orientation(star.disks[0], catalog_priority=["reasons", "sons"])
    assert star.disks[0].inclination_deg == 55.0


def test_eccentricity_and_orientation_angle_reach_the_group_view(session) -> None:
    star = make_star()
    star.disks = [
        Disk(
            method="literature",
            is_primary=True,
            eccentricity=0.12,
            eccentricity_err_lo=0.03,
            eccentricity_err_hi=0.05,
            orientation_angle_deg=170.0,
            orientation_angle_err_lo_deg=10.0,
            orientation_angle_err_hi_deg=15.0,
        )
    ]
    session.add(star)
    session.commit()
    row = wide_table(session, catalog_priority=[]).loc[star.id]
    assert (row["disk_eccentricity"], row["disk_eccentricity_err_lo"], row["disk_eccentricity_err_hi"]) == (
        0.12,
        0.03,
        0.05,
    )
    assert row["disk_orientation_angle_deg"] == 170.0
    assert (row["disk_orientation_angle_err_lo_deg"], row["disk_orientation_angle_err_hi_deg"]) == (
        10.0,
        15.0,
    )


def test_init_db_adds_columns_an_older_database_lacks(tmp_path) -> None:  # noqa: ANN001
    from sqlalchemy import inspect, text

    from avalanchedb.db import add_missing_columns, init_db, make_engine

    engine = make_engine(f"sqlite:///{tmp_path / 'old.sqlite'}")
    init_db(engine)
    with engine.begin() as connection:  # make it look like a database from before log g and [Fe/H] existed
        for column in ("logg", "logg_err_lo", "feh"):
            connection.execute(text(f"ALTER TABLE stars DROP COLUMN {column}"))
    assert "logg" not in {c["name"] for c in inspect(engine).get_columns("stars")}

    assert add_missing_columns(engine) == ["stars.logg", "stars.logg_err_lo", "stars.feh"]
    assert {"logg", "logg_err_lo", "feh"} <= {c["name"] for c in inspect(engine).get_columns("stars")}
    assert add_missing_columns(engine) == []  # nothing left to add
    init_db(engine)  # and init_db is safe to run again


def test_wide_table_takes_grain_properties_from_the_resolved_fit_else_the_assumed_one(session) -> None:
    for oid, name, resolved_status in ((1, "HD 1", "ok"), (2, "HD 2", "no_radius")):
        star = Star(simbad_oid=oid, main_id=name, ra_deg=1.0, dec_deg=1.0)
        session.add(star)
        session.flush()
        for kind, status, q in (
            ("assumed_radius", "ok", -3.2),
            ("resolved_radius", resolved_status, -3.8 if resolved_status == "ok" else None),
        ):
            session.add(SedFit(star_id=star.id, kind=kind, status=status, size_exponent=q, amin_um=q and -q))
    session.add(Star(simbad_oid=3, main_id="HD 3", ra_deg=1.0, dec_deg=1.0))
    session.commit()

    table = wide_table(session).set_index("main_id")

    assert (
        table.loc["HD 1", "disk_size_exponent"] == -3.8
        and table.loc["HD 1", "disk_model_radius"] == "resolved"
    )
    assert table.loc["HD 2", "disk_amin_um"] == 3.2 and table.loc["HD 2", "disk_model_radius"] == "assumed"
    assert pd.isna(table.loc["HD 3", "disk_size_exponent"]) and pd.isna(
        table.loc["HD 3", "disk_model_radius"]
    )
