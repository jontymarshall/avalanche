import math

import numpy as np
import pytest
from astropy.table import MaskedColumn, Table
from sqlalchemy import select

from avalanchedb.catalogs import Catalog, ColumnMapping, load_catalogs
from avalanchedb.ingest.vizier import (
    VizierError,
    build_adql,
    catalog_for_star,
    fetch_all_catalogs,
    fetch_catalog,
    match_at_j2000,
    missing_columns,
    photometry_point,
    position_at_epoch,
    store_catalog_result,
    tycho2_to_johnson,
)
from avalanchedb.models import CatalogFetch, Measurement, Photometry, Star


def make_star(session) -> Star:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=10.0, dec_deg=-20.0)
    session.add(star)
    session.flush()
    return star


def catalog(columns: list[ColumnMapping], key: str = "cat") -> Catalog:
    return Catalog(
        key=key, name="Test", vizier_id="X/1", bibcode="2000XXX", match_radius_arcsec=3.0, columns=columns
    )


def twomass_like() -> Catalog:
    return catalog(
        [
            ColumnMapping(
                column="Plx", error_column="e_Plx", parameter="parallax", unit="mas", kind="measurement"
            ),
            ColumnMapping(
                column="Jmag",
                error_column="e_Jmag",
                band="2MASS.J",
                wavelength_um=1.235,
                zero_point_jy=1594.0,
                kind="photometry",
            ),
        ]
    )


def result(**columns: list) -> Table:
    return Table({name: values for name, values in columns.items()})


def test_matched_row_stores_measurement_and_photometry(session) -> None:
    star = make_star(session)
    table = result(_r=[1.2], Plx=[20.0], e_Plx=[0.1], Jmag=[5.0], e_Jmag=[0.02])
    fetch = fetch_catalog(session, star, twomass_like(), query=lambda *_: table)
    session.commit()

    assert (fetch.status, fetch.n_candidates, fetch.separation_arcsec) == ("matched", 1, 1.2)
    plx = session.scalars(select(Measurement)).one()
    assert (plx.parameter, plx.value, plx.error, plx.unit, plx.catalog, plx.bibcode, plx.fetch_id) == (
        "parallax",
        20.0,
        0.1,
        "mas",
        "cat",
        "2000XXX",
        fetch.id,
    )
    jband = session.scalars(select(Photometry)).one()
    expected = 1594.0 * 10 ** (-0.4 * 5.0)
    assert jband.flux_jy == pytest.approx(expected)
    assert jband.flux_err_jy == pytest.approx(expected * 0.4 * math.log(10) * 0.02)
    assert jband.magnitude == 5.0 and jband.wavelength_um == 1.235 and not jband.is_upper_limit


def test_nearest_source_wins_and_candidates_counted(session) -> None:
    star = make_star(session)
    table = result(
        _r=[2.5, 0.4, 1.0], Plx=[1.0, 2.0, 3.0], e_Plx=[0.1, 0.1, 0.1], Jmag=[9.0, 9.0, 9.0], e_Jmag=[0.1] * 3
    )
    fetch = fetch_catalog(session, star, twomass_like(), query=lambda *_: table)
    assert fetch.n_candidates == 3 and fetch.separation_arcsec == 0.4
    assert session.scalars(select(Measurement.value)).one() == 2.0


def test_no_match_and_error_are_recorded(session) -> None:
    star = make_star(session)
    assert fetch_catalog(session, star, twomass_like(), query=lambda *_: None).status == "no_match"

    def failing(*_):
        raise TimeoutError("boom")

    fetch = fetch_catalog(session, star, twomass_like(), query=failing, attempts=2, backoff_seconds=0)
    session.commit()
    assert fetch.status == "error" and "boom" in fetch.error_message
    assert session.scalars(select(CatalogFetch)).one().status == "error"  # replaced, not duplicated


def test_refetch_replaces_earlier_rows(session) -> None:
    star = make_star(session)
    for plx in (20.0, 21.0):
        table = result(_r=[1.0], Plx=[plx], e_Plx=[0.1], Jmag=[5.0], e_Jmag=[0.02])
        fetch_catalog(session, star, twomass_like(), query=lambda *_, t=table: t)
        session.commit()
    assert session.scalars(select(Measurement.value)).all() == [21.0]
    assert len(session.scalars(select(Photometry)).all()) == 1
    assert len(session.scalars(select(CatalogFetch)).all()) == 1


def test_masked_values_are_skipped(session) -> None:
    star = make_star(session)
    table = Table(
        {
            "_r": [1.0],
            "Plx": MaskedColumn([0.0], mask=[True]),
            "e_Plx": [0.1],
            "Jmag": [5.0],
            "e_Jmag": MaskedColumn([0.0], mask=[True]),
        }
    )
    fetch_catalog(session, star, twomass_like(), query=lambda *_: table)
    assert session.scalars(select(Measurement)).all() == []
    jband = session.scalars(select(Photometry)).one()
    assert jband.flux_err_jy is None and jband.magnitude_err is None


def test_millijansky_flux_and_limit_flag(session) -> None:
    cat = catalog(
        [
            ColumnMapping(
                column="F850",
                error_column="e_F850",
                limit_column="l_F850",
                band="X.850",
                wavelength_um=850.0,
                flux_unit="mJy",
                kind="photometry",
            )
        ]
    )
    star = make_star(session)
    fetch_catalog(
        session, star, cat, query=lambda *_: result(_r=[1.0], F850=[4.5], e_F850=[0.0], l_F850=["<"])
    )
    point = session.scalars(select(Photometry)).one()
    assert point.flux_jy == pytest.approx(4.5e-3) and point.is_upper_limit


def test_require_positive_drops_bad_points() -> None:
    column = ColumnMapping(
        column="S09",
        error_column="e_S09",
        band="A",
        wavelength_um=9.0,
        require_positive=True,
        kind="photometry",
    )
    assert photometry_point(column, 0.5, 0.05) is not None
    assert photometry_point(column, -1.0, 0.05) is None
    assert photometry_point(column, 0.5, 0.0) is None
    assert photometry_point(column, 0.5, None) is None


def test_tycho_transform_matches_pysed() -> None:
    out = tycho2_to_johnson({"BTmag": 9.0, "VTmag": 8.0})
    assert out["VTmag"] == pytest.approx(8.0 - 0.09 * 1.0)
    assert out["BTmag"] == pytest.approx(8.0 - 0.09 + 0.85)


def test_transform_applied_during_storage_and_skipped_when_input_missing(session) -> None:
    tycho = next(c for c in load_catalogs() if c.key == "tycho2")
    star = make_star(session)
    table = result(_r=[1.0], BTmag=[9.0], e_BTmag=[0.02], VTmag=[8.0], e_VTmag=[0.01])
    fetch_catalog(session, star, tycho, query=lambda *_: table)
    bands = {p.band: p for p in session.scalars(select(Photometry))}
    assert set(bands) == {"Johnson.B", "Johnson.V"}
    assert bands["Johnson.V"].magnitude == pytest.approx(7.91)

    table = Table(
        {
            "_r": [1.0],
            "BTmag": MaskedColumn([9.0]),
            "VTmag": MaskedColumn([0.0], mask=[True]),
            "e_BTmag": [0.1],
            "e_VTmag": [0.1],
        }
    )
    fetch_catalog(session, star, tycho, query=lambda *_: table)
    assert session.scalars(select(Photometry)).all() == []  # B-V needs both bands


def test_ducati_colours_become_magnitudes_with_an_assumed_error(session) -> None:
    ducati = next(c for c in load_catalogs() if c.key == "ducati2002")
    star = make_star(session)
    values = {"_r": [1.0], "Name": ["HD 1"], "Vmag": [4.0], "U-V": [0.5], "J-V": [-0.3], "Jsig": [2.0]}
    values |= {"K-V": [-0.4], "Ksig": [8.0]}
    fetch_catalog(session, star, ducati, query=lambda *_: Table(values))
    bands = {p.band: p for p in session.scalars(select(Photometry))}
    assert set(bands) == {"Johnson.U", "Johnson.V", "Johnson.J", "Johnson.K"}  # absent colours: no point
    assert bands["Johnson.J"].magnitude == pytest.approx(3.7)
    assert bands["Johnson.J"].magnitude_err == 0.05  # a dispersion of 0.02 mag is raised to the floor
    assert bands["Johnson.K"].magnitude_err == pytest.approx(0.08)
    assert bands["Johnson.U"].magnitude_err == 0.15 and bands["Johnson.V"].magnitude_err == 0.05


def test_fetch_all_skips_placeholder_catalogs(session) -> None:
    star = make_star(session)
    catalogs = [twomass_like(), catalog([], key="placeholder")]
    fetches = fetch_all_catalogs(session, star, catalogs, query=lambda *_: None)
    assert [f.catalog for f in fetches] == ["cat"]


def test_missing_columns() -> None:
    cat = twomass_like()
    assert missing_columns(cat, ["Plx", "e_Plx", "Jmag", "e_Jmag"]) == []
    assert missing_columns(cat, ["Plx", "Jmag"]) == ["e_Plx", "e_Jmag"]


def test_check_response_flags_silent_server_errors() -> None:
    from avalanchedb.ingest.vizier import VizierError, check_response

    check_response("<VOTABLE><TABLEDATA><TR><TD>1</TD></TR></TABLEDATA></VOTABLE>")  # data: fine
    check_response("<VOTABLE>no rows, no error: a real empty result</VOTABLE>")
    with pytest.raises(VizierError):
        check_response("<INFO>Report from: stdb_pg, Status: STDB_ERR Postgres connect error</INFO>")
    check_response("<TR> ... STDB_ERR on a secondary table, but rows came back")


def test_servers_are_tried_in_turn(monkeypatch) -> None:
    from avalanchedb.ingest.vizier import VizierError, _on_each_server

    monkeypatch.setenv("AVALANCHEDB_VIZIER_SERVER", "down.example, up.example")
    seen = []

    def action(server: str):
        seen.append(server)
        if server == "down.example":
            raise TimeoutError("no route")
        return "answer"

    assert _on_each_server(action) == "answer" and seen == ["down.example", "up.example"]

    def always_down(server: str):
        raise TimeoutError(server)

    with pytest.raises(VizierError, match="down.example.*up.example"):
        _on_each_server(always_down)


def gaia() -> Catalog:
    return next(c for c in load_catalogs() if c.key == "gaia_dr3")


def test_gaia_is_a_tap_catalog() -> None:
    cat = gaia()
    assert cat.service == "tap" and cat.tap_table == "gaiadr3.gaia_source" and cat.epoch == 2016.0
    with pytest.raises(ValueError, match="tap_url"):
        Catalog(key="x", name="X", vizier_id="X", bibcode="B", match_radius_arcsec=1.0, service="tap")


def test_build_adql_selects_everything_needed_once() -> None:
    adql = build_adql(gaia(), 25.62214382, -53.74083096)
    assert adql.startswith("SELECT TOP 200 ra, dec, pmra, pmdec, source_id, parallax, parallax_error")
    assert (
        "FROM gaiadr3.gaia_source" in adql and "CIRCLE('ICRS', 25.62214382, -53.74083096, 0.00916667)" in adql
    )
    assert "1.0857362/phot_g_mean_flux_over_error AS e_phot_g_mag" in adql
    assert adql.count("pmra,") == 1 and ", e_phot_g_mag," not in adql  # aliases are not selected as columns


def test_match_moves_candidates_back_to_j2000() -> None:
    cat = gaia()
    # A star at J2000 (10, -20) moving 1"/yr in dec: in 2016 it sits 16" north. Unmoved, it is far outside 3".
    moved = Table(
        {"ra": [10.0], "dec": [-20.0 + 16 / 3600], "pmra": [0.0], "pmdec": [1000.0], "source_id": [1]}
    )
    still = Table({"ra": [10.0], "dec": [-20.0 + 16 / 3600], "pmra": [0.0], "pmdec": [0.0], "source_id": [2]})
    hit = match_at_j2000(moved, cat, 10.0, -20.0)
    assert hit is not None and hit["_r"][0] < 0.01
    assert match_at_j2000(still, cat, 10.0, -20.0) is None


def test_match_without_proper_motion_and_empty_input() -> None:
    cat = gaia()
    table = Table(
        {
            "ra": [10.0],
            "dec": [-20.0],
            "pmra": MaskedColumn([0.0], mask=[True]),
            "pmdec": MaskedColumn([0.0], mask=[True]),
        }
    )
    assert match_at_j2000(table, cat, 10.0, -20.0 + 1 / 3600)["_r"][0] == pytest.approx(1.0, abs=0.01)
    assert match_at_j2000(table[:0], cat, 10.0, -20.0) is None


def test_source_id_is_stored_from_id_column(session) -> None:
    cat = catalog(
        [ColumnMapping(column="Plx", parameter="parallax", unit="mas", kind="measurement")], key="hipparcos"
    ).model_copy(update={"id_column": "HIP"})
    star = make_star(session)
    fetch = fetch_catalog(session, star, cat, query=lambda *_: result(_r=[1.0], Plx=[20.0], HIP=[7978]))
    assert fetch.source_id == "7978"


def test_position_at_epoch_follows_proper_motion() -> None:
    star = Star(simbad_oid=1, main_id="X", ra_deg=10.0, dec_deg=0.0, pm_ra_masyr=1000.0, pm_dec_masyr=-500.0)
    ra, dec = position_at_epoch(star, 1990.0)  # ten years before J2000: 10" west, 5" north
    assert ra == pytest.approx(10.0 - 10 / 3600) and dec == pytest.approx(5 / 3600)
    assert position_at_epoch(star, None) == (10.0, 0.0)
    assert position_at_epoch(Star(simbad_oid=2, main_id="Y", ra_deg=1.0, dec_deg=2.0), 1990.0) == (1.0, 2.0)


def test_simbad_proper_motion_moves_the_search_when_gaia_has_none() -> None:
    star = Star(
        simbad_oid=1,
        main_id="X",
        ra_deg=10.0,
        dec_deg=0.0,
        simbad_pm_ra_masyr=1000.0,
        simbad_pm_dec_masyr=-500.0,
    )
    ra, dec = position_at_epoch(star, 1990.0)
    assert ra == pytest.approx(10.0 - 10 / 3600) and dec == pytest.approx(5 / 3600)
    star.pm_ra_masyr, star.pm_dec_masyr = 0.0, 0.0  # Gaia's proper motion wins when there is one
    assert position_at_epoch(star, 1990.0) == (10.0, 0.0)


def test_vizier_search_is_centred_at_the_catalog_epoch(session) -> None:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=10.0, dec_deg=0.0, pm_ra_masyr=0.0, pm_dec_masyr=2000.0)
    session.add(star)
    session.flush()
    seen = []

    def query(cat, ra, dec):
        seen.append((ra, dec))

    old_catalog = twomass_like().model_copy(update={"epoch": 1990.0})
    fetch_catalog(session, star, old_catalog, query=query)
    assert seen[0][1] == pytest.approx(-20 / 3600)  # moving north at 2"/yr, so it was 20" south in 1990


def test_a_server_side_failure_is_stored_with_the_mirror_and_a_short_message(monkeypatch) -> None:
    from avalanchedb.ingest.vizier import VizierError, _on_each_server, check_response

    with pytest.raises(VizierError) as short:
        check_response("<INFO>Status: STDB_ERR Postgres connect error</INFO>")
    assert str(short.value) == "database unavailable or catalog not hosted"  # not the long VizieR wording

    monkeypatch.setenv("AVALANCHEDB_VIZIER_SERVER", "vizier.nao.ac.jp,vizier.china-vo.org")

    def action(server: str):
        check_response("<INFO>STDB_ERR</INFO>")

    with pytest.raises(VizierError) as both:
        _on_each_server(action)
    assert str(both.value) == (
        "vizier.nao.ac.jp: VizierError: database unavailable or catalog not hosted; "
        "vizier.china-vo.org: VizierError: database unavailable or catalog not hosted"
    )


def test_the_stored_error_does_not_repeat_the_catalog_id(session) -> None:
    from avalanchedb.ingest.vizier import fetch_catalog

    star = Star(simbad_oid=3, main_id="HD 3", ra_deg=1.0, dec_deg=2.0)
    session.add(star)
    session.flush()

    def broken(catalog, ra, dec):  # noqa: ANN001, ANN202
        raise ConnectionError("boom")

    fetch = fetch_catalog(session, star, gaia(), query=broken, attempts=1, backoff_seconds=0)
    assert fetch.status == "error" and fetch.error_message == "boom"  # the id (vizier_id) is shown beside it


def test_a_retry_moves_the_cone_a_hair_so_a_mirror_that_fails_one_exact_cone_can_answer(session) -> None:
    star = make_star(session)
    centres: list[tuple[float, float]] = []
    table = result(_r=[1.0], Plx=[20.0], e_Plx=[0.1], Jmag=[5.0], e_Jmag=[0.02])

    def fails_the_first_exact_cone(_catalog, ra: float, dec: float):  # noqa: ANN202
        centres.append((ra, dec))
        if len(centres) == 1:
            raise VizierError("database unavailable or catalog not hosted")
        return table

    fetch = fetch_catalog(session, star, twomass_like(), query=fails_the_first_exact_cone, backoff_seconds=0)
    assert fetch.status == "matched" and len(centres) == 2
    assert centres[1][0] - centres[0][0] == pytest.approx(1e-6) and centres[1][1] == centres[0][1]


def test_a_fast_mover_gets_a_wider_search_and_slow_stars_do_not() -> None:
    catalogs = {c.key: c for c in load_catalogs()}
    fast = Star(ra_deg=39.0, dec_deg=6.9, simbad_pm_ra_masyr=1779.0, simbad_pm_dec_masyr=1477.0)
    slow = Star(ra_deg=39.0, dec_deg=6.9, pm_ra_masyr=3.0, pm_dec_masyr=4.0)
    # HD 16160: 2MASS lies 3.1 arcsec from the nominal-epoch position, Tycho-2 only at its 1991.5 one
    assert catalog_for_star(fast, catalogs["twomass"]).match_radius_arcsec > 7.0
    assert catalog_for_star(fast, catalogs["tycho2"]).match_radius_arcsec > 13.0
    assert catalog_for_star(slow, catalogs["twomass"]).match_radius_arcsec < 3.02
    assert catalog_for_star(fast, catalogs["hipparcos"]) is catalogs["hipparcos"]  # an exact epoch
    adql = build_adql(catalogs["gaia_dr3"], 39.0, 6.9)
    assert "pmra*pmra + pmdec*pmdec > 2250000" in adql and "0.05555556" in adql


def test_chen_2014_upper_limits_are_stored_as_limits(session) -> None:
    catalog = next(c for c in load_catalogs() if c.key == "spitzer_chen2014")
    star = Star(simbad_oid=1, main_id="CD-49 3390", ra_deg=122.6, dec_deg=-49.4)
    session.add(star)
    row = {"F13": 2.63, "e_F13": 0.38, "F24": 0.76, "e_F24": 0.04, "F31": 439.2, "e_F31": np.nan}
    row |= {"F70": np.nan, "e_F70": np.nan, "l_F13": "", "l_F31": "<", "l_F70": "", "_r": 0.03}
    store_catalog_result(session, star, catalog, Table(rows=[row]))
    limits = {p.band: p.is_upper_limit for p in star.photometry}
    assert limits == {"Spitzer.IRS13": False, "Spitzer.MIPS24": False, "Spitzer.IRS31": True}


def test_a_compilation_gives_each_point_its_own_reference_and_limit(session) -> None:
    """Cotten & Song (2016): per-point references, no limit flag, and predicted fluxes that are not read."""
    compilation = next(c for c in load_catalogs() if c.key == "cotten2016")
    assert not [c for c in compilation.columns if c.column.startswith("p") and c.column[1:2] != "A"]
    star = make_star(session)
    row = {"Name": "HD 1", "_r": 0.4, "W3": 0.05, "e_W3": 0.001}
    row |= {"MIPS24": 0.030, "e_MIPS24": 0.0, "r_MIPS24": "Chen et al. 2014"}
    row |= {"MIPS70": 0.020, "e_MIPS70": np.nan, "r_MIPS70": "Su et al. 2006"}
    row |= {"IRAS100": -0.6, "e_IRAS100": np.nan}
    store_catalog_result(session, star, compilation, Table(rows=[row]))
    points = {p.band: p for p in star.photometry}
    assert set(points) == {"WISE.W3", "Spitzer.MIPS24", "Spitzer.MIPS70"}  # no negative IRAS flux
    assert points["WISE.W3"].bibcode == "2014yCat.2328....0C"
    assert points["Spitzer.MIPS24"].bibcode == "2014ApJS..211...25C"
    assert points["Spitzer.MIPS24"].flux_err_jy is None and not points["Spitzer.MIPS24"].is_upper_limit
    assert points["Spitzer.MIPS70"].bibcode == "2006ApJ...653..675S"
    assert points["Spitzer.MIPS70"].is_upper_limit and points["Spitzer.MIPS70"].flux_jy == 0.020
