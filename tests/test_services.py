import pytest
from astropy.table import Table
from sqlalchemy import select

from avalanchedb.catalogs import Catalog, ColumnMapping
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError
from avalanchedb.models import CatalogFetch, Measurement, Photometry, Star
from avalanchedb.services import (
    adopt_astrometry,
    default_catalogs,
    get_or_fetch_star,
    known_names,
    refresh_star,
)


def simbad(oid: int = 1, main_id: str = "HD 1", names: tuple[str, ...] = ("HD 1", "HIP 1")) -> SimbadStar:
    return SimbadStar(oid, main_id, 10.0, -20.0, "Star", "G0", names)


def make_resolver(calls: list[str]):
    def resolver(name: str) -> SimbadStar:
        calls.append(name)
        if name.lower().startswith("nosuch"):
            raise StarNotFoundError(name)
        return simbad()

    return resolver


GAIA = Catalog(
    key="gaia_dr3",
    name="Gaia",
    vizier_id="g",
    bibcode="G",
    match_radius_arcsec=3.0,
    columns=[
        ColumnMapping(column="Plx", error_column="e", parameter="parallax", unit="mas", kind="measurement"),
        ColumnMapping(column="pmra", error_column="e", parameter="pm_ra", unit="mas/yr", kind="measurement"),
        ColumnMapping(
            column="pmdec", error_column="e", parameter="pm_dec", unit="mas/yr", kind="measurement"
        ),
    ],
)
HIP = Catalog(
    key="hipparcos",
    name="Hipparcos",
    vizier_id="h",
    bibcode="H",
    match_radius_arcsec=3.0,
    columns=[
        ColumnMapping(column="Plx", error_column="e", parameter="parallax", unit="mas", kind="measurement")
    ],
)


def gaia_query(plx: float = 20.0, err: float = 0.5):
    """A fake catalog query: Gaia gets (plx, err) and proper motions, Hipparcos a parallax of 21 +- 1 mas."""

    def query(cat: Catalog, ra: float, dec: float) -> Table | None:
        if cat.key == "gaia_dr3":
            return Table({"_r": [0.1], "Plx": [plx], "pmra": [100.0], "pmdec": [-50.0], "e": [err]})
        return Table({"_r": [0.2], "Plx": [21.0], "e": [1.0]})

    return query


def test_miss_resolves_fetches_and_adopts(session) -> None:
    calls: list[str] = []
    resolver = make_resolver(calls)
    star = get_or_fetch_star(session, "hd 1", resolver=resolver, query=gaia_query(), catalogs=[GAIA, HIP])
    assert calls == ["hd 1"] and star.main_id == "HD 1"
    assert star.parallax_source == "gaia_dr3" and star.parallax_mas == 20.0
    assert star.distance_pc == pytest.approx(50.0)
    assert (star.pm_ra_masyr, star.pm_dec_masyr, star.pm_ra_err_hi_masyr) == (100.0, -50.0, 0.5)
    statuses = {f.catalog: f.status for f in session.scalars(select(CatalogFetch))}
    assert statuses == {"gaia_dr3": "matched", "hipparcos": "matched"}


def test_hit_uses_no_network(session) -> None:
    calls: list[str] = []
    get_or_fetch_star(session, "HD 1", resolver=make_resolver(calls), query=gaia_query(), catalogs=[GAIA])
    again = get_or_fetch_star(session, "  hip   1 ", resolver=make_resolver(calls), catalogs=[GAIA])
    assert calls == ["HD 1"] and again.main_id == "HD 1"


def test_new_name_of_stored_star_adds_alias_without_refetching(session) -> None:
    calls: list[str] = []
    get_or_fetch_star(session, "HD 1", resolver=make_resolver(calls), query=gaia_query(), catalogs=[GAIA])
    fetches_before = session.scalars(select(CatalogFetch)).all()

    def must_not_query(*_):
        raise AssertionError("catalogs must not be queried again")

    resolver = make_resolver(calls)
    star = get_or_fetch_star(session, "Gliese 999", resolver=resolver, query=must_not_query, catalogs=[GAIA])
    assert "Gliese 999" in known_names(session, star)
    assert session.scalars(select(CatalogFetch)).all() == fetches_before
    assert len(session.scalars(select(Star)).all()) == 1


def test_unknown_name_raises_and_stores_nothing(session) -> None:
    with pytest.raises(StarNotFoundError):
        get_or_fetch_star(
            session, "NoSuch 1", resolver=make_resolver([]), query=gaia_query(), catalogs=[GAIA]
        )
    assert session.scalars(select(Star)).all() == []


def test_catalog_failure_is_recorded_not_raised(session) -> None:
    def broken(*_):
        raise TimeoutError("down")

    star = get_or_fetch_star(
        session, "HD 1", resolver=make_resolver([]), query=broken, catalogs=[GAIA], attempts=1
    )
    fetch = session.scalars(select(CatalogFetch)).one()
    assert fetch.status == "error" and star.parallax_mas is None and star.distance_pc is None


def test_hipparcos_is_the_parallax_fallback(session) -> None:
    def hip_only(cat: Catalog, ra: float, dec: float) -> Table | None:
        return Table({"_r": [0.2], "Plx": [21.0], "e": [1.0]}) if cat.key == "hipparcos" else None

    star = get_or_fetch_star(
        session, "HD 1", resolver=make_resolver([]), query=hip_only, catalogs=[GAIA, HIP]
    )
    assert star.parallax_source == "hipparcos" and star.parallax_mas == 21.0
    assert star.pm_ra_masyr is None  # proper motions are Gaia's only


def test_distance_errors_are_asymmetric(session) -> None:
    query = gaia_query(plx=10.0, err=2.0)
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=query, catalogs=[GAIA])
    assert star.distance_pc == pytest.approx(100.0)
    assert star.distance_err_lo_pc == pytest.approx(100.0 - 1000 / 12)  # nearer end
    assert star.distance_err_hi_pc == pytest.approx(1000 / 8 - 100.0)  # farther end, larger
    assert star.distance_err_hi_pc > star.distance_err_lo_pc


def test_distance_upper_error_empty_when_parallax_interval_reaches_zero(session) -> None:
    query = gaia_query(plx=2.0, err=3.0)
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=query, catalogs=[GAIA])
    assert star.distance_pc == pytest.approx(500.0) and star.distance_err_hi_pc is None


def test_non_positive_parallax_gives_no_distance(session) -> None:
    query = gaia_query(plx=-1.0, err=1.0)
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=query, catalogs=[GAIA])
    assert star.parallax_mas == -1.0 and star.distance_pc is None


def test_refresh_replaces_old_values_and_recovers_from_errors(session) -> None:
    def broken(*_):
        raise TimeoutError("down")

    get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=broken, catalogs=[GAIA], attempts=1)
    star = refresh_star(session, "HD 1", query=gaia_query(plx=25.0), catalogs=[GAIA])
    assert star.parallax_mas == 25.0 and star.distance_pc == pytest.approx(40.0)
    star = refresh_star(session, "HD 1", query=gaia_query(plx=40.0), catalogs=[GAIA])
    assert star.distance_pc == pytest.approx(25.0)
    assert len(session.scalars(select(CatalogFetch)).all()) == 1
    parallaxes = session.scalars(select(Measurement.value).where(Measurement.parameter == "parallax")).all()
    assert parallaxes == [40.0]


def test_refresh_keeps_manual_rows_and_unknown_star_raises(session) -> None:
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=gaia_query(), catalogs=[GAIA])
    session.add(Measurement(star_id=star.id, parameter="note", value=1.0, catalog="manual"))  # fetch_id NULL
    session.add(Photometry(star_id=star.id, band="X", wavelength_um=1.0, flux_jy=1.0, catalog="manual"))
    session.commit()
    refresh_star(session, "HD 1", query=gaia_query(), catalogs=[GAIA])
    assert session.scalars(select(Measurement).where(Measurement.catalog == "manual")).one().value == 1.0
    assert session.scalars(select(Photometry).where(Photometry.catalog == "manual")).one().flux_jy == 1.0
    with pytest.raises(LookupError):
        refresh_star(session, "Nobody", catalogs=[GAIA])


def test_adopt_clears_values_when_measurements_disappear(session) -> None:
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=gaia_query(), catalogs=[GAIA])
    session.query(Measurement).delete()
    adopt_astrometry(session, star)
    assert star.parallax_mas is None and star.distance_pc is None and star.pm_ra_masyr is None


def test_default_catalogs_are_verified_and_configured() -> None:
    catalogs = default_catalogs()
    assert catalogs and all(c.verified and c.columns for c in catalogs)
    assert "gaia_dr3" in {c.key for c in catalogs}


def test_gaia_is_fetched_first_so_later_searches_use_its_proper_motion(session) -> None:
    positions = {}

    def query(cat: Catalog, ra: float, dec: float) -> Table | None:
        positions[cat.key] = (ra, dec)
        if cat.key == "gaia_dr3":
            return Table({"_r": [0.1], "Plx": [20.0], "pmra": [0.0], "pmdec": [1000.0], "e": [0.5]})
        return None

    old_hip = HIP.model_copy(update={"epoch": 1990.0})
    get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=query, catalogs=[old_hip, GAIA])
    assert positions["gaia_dr3"] == (
        10.0,
        -20.0,
    )  # Gaia is searched at J2000 (the catalog list order is ignored)
    assert positions["hipparcos"][1] == pytest.approx(-20.0 - 10 / 3600)  # 1"/yr north: 10" south in 1990


def test_a_new_star_is_fitted_once_and_a_stored_star_is_not(session) -> None:
    fitted: list[str] = []
    calls: list[str] = []
    resolver = make_resolver(calls)

    def fit(_session, star) -> None:  # noqa: ANN001
        fitted.append(star.main_id)

    get_or_fetch_star(session, "HD 1", resolver=resolver, query=gaia_query(), fit=fit)
    get_or_fetch_star(session, "HD 1", resolver=resolver, query=gaia_query(), fit=fit)
    get_or_fetch_star(session, "HIP 1", resolver=resolver, query=gaia_query(), fit=fit)
    assert fitted == ["HD 1"]


def test_a_failing_fit_keeps_the_fetched_star(session) -> None:
    def broken(_session, _star) -> None:  # noqa: ANN001
        raise RuntimeError("no model grid")

    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=gaia_query(), fit=broken)
    assert star.main_id == "HD 1"
    assert session.scalars(select(Star)).all()[0].parallax_mas is not None


def test_gaia_dr2_parallax_is_the_last_choice(session) -> None:
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=gaia_query(), catalogs=[GAIA])
    session.add_all(
        [
            Measurement(star_id=star.id, parameter="parallax", value=19.0, error=0.4, catalog="gaia_dr2"),
            Measurement(star_id=star.id, parameter="parallax", value=21.0, error=0.4, catalog="hipparcos"),
        ]
    )
    session.flush()
    adopt_astrometry(session, star)
    assert star.parallax_source == "gaia_dr3"  # DR3 first, then Hipparcos, then DR2
    for measurement in session.scalars(select(Measurement).where(Measurement.catalog != "hipparcos")):
        if measurement.parameter == "parallax" and measurement.catalog == "gaia_dr3":
            session.delete(measurement)
    session.flush()
    adopt_astrometry(session, star)
    assert (star.parallax_source, star.parallax_mas) == ("hipparcos", 21.0)
    for measurement in session.scalars(select(Measurement).where(Measurement.catalog == "hipparcos")):
        session.delete(measurement)
    session.flush()
    adopt_astrometry(session, star)
    assert (star.parallax_source, star.parallax_mas) == ("gaia_dr2", 19.0)
