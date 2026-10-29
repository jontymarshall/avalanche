import math

import pytest
from astropy.table import MaskedColumn, Table
from sqlalchemy import select

from stardb.catalogs import Catalog, ColumnMapping, load_catalogs
from stardb.ingest.vizier import (
    fetch_all_catalogs,
    fetch_catalog,
    missing_columns,
    photometry_point,
    tycho2_to_johnson,
)
from stardb.models import CatalogFetch, Measurement, Photometry, Star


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
    from stardb.ingest.vizier import VizierError, check_response

    check_response("<VOTABLE><TABLEDATA><TR><TD>1</TD></TR></TABLEDATA></VOTABLE>")  # data: fine
    check_response("<VOTABLE>no rows, no error: a real empty result</VOTABLE>")
    with pytest.raises(VizierError):
        check_response("<INFO>Report from: stdb_pg, Status: STDB_ERR Postgres connect error</INFO>")
    check_response("<TR> ... STDB_ERR on a secondary table, but rows came back")


def test_servers_are_tried_in_turn(monkeypatch) -> None:
    from stardb.ingest.vizier import VizierError, _on_each_server

    monkeypatch.setenv("STARDB_VIZIER_SERVER", "down.example, up.example")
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
