import json

import pytest
from dash import no_update
from fastapi.testclient import TestClient
from test_api import InlineExecutor, nothing_found, resolver
from test_sed import GRID, make_star

from avalanchedb.api import create_app
from avalanchedb.dashboard import view
from avalanchedb.dashboard.app import (
    create_dash_app,
    job_message,
    render_star,
    star_from_search,
    star_json,
    step_job,
)
from avalanchedb.dashboard.client import ApiClient, ApiError
from avalanchedb.dashboard.figures import sed_figure
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import JobManager
from avalanchedb.models import Alias, Star
from avalanchedb.sed.fit import fit_star_sed


class LocalClient(ApiClient):
    """The dashboard's API client, wired to an in-process API instead of the network."""

    def __init__(self, test_client: TestClient) -> None:
        self.base_url = "local"
        self._test_client = test_client

    def _request(self, method: str, path: str, **kwargs: object):  # noqa: ANN202
        return self._test_client.request(method, path, **kwargs)


class UnreachableClient(ApiClient):
    def __init__(self) -> None:
        self.base_url = "nowhere"

    def _request(self, method: str, path: str, **kwargs: object):  # noqa: ANN202
        raise ApiError("cannot reach the avalanchedb API at nowhere")


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'dash.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def api(factory) -> LocalClient:  # noqa: ANN001
    app = create_app(
        factory,
        resolver=resolver,
        query=nothing_found,
        grid=GRID,
        jobs=JobManager(factory, InlineExecutor()),
    )
    return LocalClient(TestClient(app))


def stored_star(session) -> Star:  # noqa: ANN001
    """The synthetic star of the SED tests, findable by the name HD 1."""
    star = make_star(session)
    star.aliases.append(Alias("HD 1"))
    session.commit()
    return star


@pytest.fixture
def fitted(factory) -> None:  # noqa: ANN001
    """A synthetic star named HD 1 with its SED fitted."""
    with factory() as session:
        fit_star_sed(session, stored_star(session), grid=GRID)
        session.commit()


# --- text helpers ---


def test_values_with_errors_and_limits() -> None:
    assert view.with_errors(6249.4, 86.0, 89.0) == "6249 (-86 / +89)"
    assert view.with_errors(57.64, 0.045, 0.045) == "57.64 ± 0.045"
    assert view.with_errors(1.5) == "1.5" and view.with_errors(None, 1, 1) == "–"
    assert view.limited(125.0, upper=True) == "< 125" and view.limited(77.0, lower=True) == "> 77"
    record = {
        "radius_au": 125.0,
        "radius_is_upper_limit": True,
        "radius_err_lo_au": 3.0,
        "radius_err_hi_au": 3.0,
    }
    assert view.limit_field(record, "radius", "_au") == "< 125"  # a limit shows no errors


def test_star_from_search() -> None:
    assert star_from_search("?star=HD%2010647") == "HD 10647"
    assert star_from_search("?star=%2A%20tau%20Cet") == "* tau Cet"
    assert (
        star_from_search("") is None and star_from_search(None) is None and star_from_search("?star=") is None
    )


def test_the_fits_are_two_tables_with_their_own_headings(api, fitted) -> None:  # noqa: ANN001
    from avalanchedb.dashboard.app import fit_tables

    page = str(fit_tables(api.star("HD 1"), None))
    assert page.index("Modified blackbody") < page.index("R_bb (au)") < page.index("Dust model (artefact)")
    assert page.index("Dust model (artefact)") < page.index("a_min (µm)")
    assert "Free temperature" not in page and "R_bb (au)" not in page[page.index("Dust model (artefact)") :]


def test_json_export_holds_the_record_and_the_curves(api, fitted) -> None:  # noqa: ANN001
    filename, text = star_json(api, "?star=hd 1")
    assert filename.endswith(".json")
    data = json.loads(text)
    assert (
        "aliases" not in data["record"] and "HD 1" in text
    )  # no alternative names, only the main identifier
    assert set(data["record"]["star"]) >= {"star_id", "main_id"}  # the database id and the common name
    assert data["record"]["star"]["main_id"] and data["record"]["photometry"]
    assert set(data["sed_curves"]["fits"]) >= {"free"}
    assert star_json(api, "") is None and star_json(api, "?star=nobody") is None


# --- the page for a fitted star ---


def test_page_for_a_fitted_star(api, fitted) -> None:  # noqa: ANN001
    result = render_star(api, "?star=hd 1")
    name, message, content_hidden, fetch_hidden, refresh_hidden, fit_hidden, *sections, curves = result
    assert name == "hd 1" and content_hidden is False
    assert "No filter curve for" in str(message)  # the synthetic bands have no filters
    assert (fetch_hidden, refresh_hidden, fit_hidden) == (True, False, False)
    assert len(sections) == 8 and all(section is not no_update for section in sections)
    assert (
        sections[6] == f"Photometry ({len(api.star('HD 1')['photometry'])} points)"
    )  # the counts head the tables
    assert sections[7] == "Catalog queries (0)"
    assert curves is not None and set(curves["fits"]) >= {"free"}


def test_rows_of_a_fitted_star(api, fitted) -> None:  # noqa: ANN001
    detail = api.star("HD 1")
    summary = dict(view.summary_rows(detail))
    assert summary["Main identifier"] == "HD 1" and summary["Teff (K)"].startswith("5")
    assert (
        summary["log g (cgs)"] == "4.5" and summary["[Fe/H]"] == "0"
    )  # the one-node test grid keeps its start values
    fits = view.fit_rows(detail)  # the dust-model fits only
    kinds = {row["fit"] for row in fits}
    assert "Assumed radius (dust model)" in kinds and kinds <= {
        "Assumed radius (dust model)",
        "Resolved radius (dust model)",
    }
    assert all(row["component"] in ("cold", "+ warm blackbody", "+ inner belt") for row in fits)
    blackbody = view.blackbody_rows(detail)
    assert "fit" not in blackbody[0] and {"R_bb (au)", "λ0 (µm)", "β"} <= set(blackbody[0])
    assert "q" not in blackbody[0] and "a_min (µm)" not in blackbody[0]
    free = next(r for r in blackbody if r["component"] == "cold")
    assert free["T (K)"].startswith("5") and "/" in free["χ² / dof"]
    rows = view.photometry_rows(api.sed("HD 1")["points"])
    assert len(rows) == len(detail["photometry"]) and {r["used in fit"] for r in rows} == {"yes"}
    assert view.catalog_rows(detail) == [] and view.observation_rows(detail) == []


def test_figure_draws_the_chosen_fits(api, fitted) -> None:  # noqa: ANN001
    curves = api.sed("HD 1")
    names = {trace.name for trace in sed_figure(curves).data}
    assert "Star (PHOENIX-ACES)" in names  # the test grid
    assert {"Modified blackbody", "Modified blackbody total", "Catalog photometry"} <= names
    renamed = sed_figure({**curves, "model_grid": "BT-NextGen"})
    assert "Star (BT-NEXTGEN)" in {trace.name for trace in renamed.data}
    only_free = {trace.name for trace in sed_figure(curves, ("free",)).data}
    assert "Assumed radius (dust model)" not in only_free and "Modified blackbody" in only_free
    assert len(sed_figure(None).data) == 0  # nothing to draw yet


def test_star_without_a_fit_shows_photometry_and_offers_the_fit(api, factory) -> None:  # noqa: ANN001
    with factory() as session:
        stored_star(session)  # photometry, but no fit yet
    name, message, content_hidden, *_rest = render_star(api, "?star=HD 1")
    *_, photometry, _catalogs, _photometry_title, _catalogs_title, curves = _rest[3:]
    assert content_hidden is False and curves is None
    assert "No SED fit yet" in str(_rest[5]) or "No SED fit yet" in str(_rest[5].children)
    assert photometry is not no_update


def test_unknown_star_offers_to_fetch_it(api) -> None:  # noqa: ANN001
    name, message, content_hidden, fetch_hidden, refresh_hidden, fit_hidden, *_ = render_star(
        api, "?star=HD 9"
    )
    assert content_hidden is True and (fetch_hidden, refresh_hidden, fit_hidden) == (False, True, True)
    assert "not in the database" in message.children


def test_no_star_asked_for_and_unreachable_api(api) -> None:  # noqa: ANN001
    name, message, content_hidden, fetch_hidden, *_ = render_star(api, "")
    assert name == "" and content_hidden is True and fetch_hidden is True
    error = render_star(UnreachableClient(), "?star=HD 1")
    assert "cannot reach" in error[1].children and error[2] is True


# --- jobs ---


def test_fetch_button_starts_a_job_that_finishes_and_reloads_the_page(api, factory) -> None:  # noqa: ANN001
    job, polling_stopped, reload, status = step_job(api, "btn-fetch", "?star=HD 7", None, 0)
    assert job["status"] == "done" and polling_stopped is True and reload == 1
    assert "Finished" in status.children and status.className == "notice ok"
    with factory() as session:
        assert session.query(Star).count() == 1


def test_a_job_still_running_keeps_the_polling_on(api) -> None:  # noqa: ANN001
    running = {"id": "x", "action": "fetch", "name": "HD 7", "status": "running", "message": ""}

    class Slow(LocalClient):
        def job(self, job_id: str) -> dict:
            return running

    job, polling_stopped, reload, status = step_job(Slow(api._test_client), None, "?star=HD 7", running, 3)
    assert polling_stopped is False and reload is no_update
    assert status.className == "notice busy" and "HD 7" in status.children


def test_a_failed_job_is_reported_without_reloading(api) -> None:  # noqa: ANN001
    job, polling_stopped, reload, status = step_job(api, "btn-fetch", "?star=nosuch star", None, 0)
    assert job["status"] == "failed" and polling_stopped is True and reload is no_update
    assert status.className == "notice error" and "StarNotFoundError" in status.children


def test_job_steps_with_nothing_to_do(api) -> None:  # noqa: ANN001
    assert step_job(api, "poll", "?star=HD 7", None, 0) == (None, True, no_update, None)
    assert step_job(api, "btn-fit", "", None, 0) == (no_update,) * 4  # no star in the address
    refused = step_job(api, "btn-refresh", "?star=HD 404", None, 0)  # the API says 404: not stored
    assert refused[0] is None and refused[1] is True and "error" in refused[3].className


def test_job_message_wording() -> None:
    assert job_message({"action": "fit", "name": "HD 1", "status": "queued", "message": ""})[0] == "busy"
    assert job_message({"action": "fit", "name": "HD 1", "status": "done", "message": "star ok"}) == (
        "ok",
        "Finished: star ok.",
    )


def test_the_page_builds_and_serves() -> None:
    app = create_dash_app(UnreachableClient())
    client = app.server.test_client()
    assert client.get("/").status_code == 200 and client.get("/_dash-layout").status_code == 200
    assert client.get("/assets/style.css").status_code == 200


def test_photometry_and_catalog_queries_start_collapsed() -> None:
    from dash import html

    app = create_dash_app(UnreachableClient())
    details = {
        d.children[0].id: d for d in app.layout._traverse() if isinstance(d, html.Details)
    }  # the title of each collapsible section -> the section
    assert {"photometry-title", "catalogs-title"} <= set(details)
    assert not any(d.open for d in details.values() if getattr(d, "open", None) is not None)


# --- the catalog and photometry tables ---


def test_catalog_notes_carry_the_vizier_id_and_a_short_error() -> None:
    long_error = "VizierError: VizieR server reported an error (database unavailable or catalog not hosted)"
    old_message = f"II/59B: vizier.nao.ac.jp: {long_error}; vizier.china-vo.org: {long_error}"
    detail = {
        "catalog_fetches": [
            {"catalog": "allwise", "status": "matched", "vizier_id": "II/328/allwise", "error_message": None},
            {"catalog": "td1", "status": "error", "vizier_id": "II/59B", "error_message": old_message},
            {"catalog": "gaia_dr3", "status": "matched", "vizier_id": None, "error_message": None},
        ]
    }
    notes = {row["catalog"]: row["note"] for row in view.catalog_rows(detail)}
    assert notes["allwise"] == "VizieR II/328/allwise"
    assert notes["td1"] == (
        "VizieR II/59B · vizier.nao.ac.jp: VizierError: database unavailable or catalog not hosted; "
        "vizier.china-vo.org: VizierError: database unavailable or catalog not hosted"
    )
    assert (
        "VizieR server reported" not in notes["td1"] and notes["gaia_dr3"] == ""
    )  # a TAP catalog has no VizieR id


def test_rows_are_faded_or_red_by_what_they_show() -> None:
    from avalanchedb.dashboard.app import catalog_row_class, photometry_row_class, table

    assert (
        photometry_row_class({"used in fit": "no"}) == "dim"
        and photometry_row_class({"used in fit": "yes"}) is None
    )
    assert (
        catalog_row_class({"status": "no match"}) == "dim" and catalog_row_class({"status": "error"}) == "bad"
    )
    assert catalog_row_class({"status": "matched"}) is None
    rows = [{"status": "matched"}, {"status": "no match"}, {"status": "error"}]
    body = table(rows, catalog_row_class).children.children[1].children
    assert [tr.className for tr in body] == [None, "dim", "bad"]


def test_api_gives_the_vizier_id_of_each_catalog_query(api) -> None:  # noqa: ANN001
    api.start_job("fetch", "HD 7")
    detail = api.star("HD 7")
    ids = {f["catalog"]: f["vizier_id"] for f in detail["catalog_fetches"]}
    assert (
        ids["allwise"] == "II/328/allwise" and ids["gaia_dr3"] is None
    )  # Gaia is read over TAP, not from VizieR


def test_fluxes_are_written_without_scientific_notation() -> None:
    assert view.flux_text(16080.0, 210.0) == "16080 ± 210"  # not 1.608e+04 ± 2.1e+02
    assert view.flux_text(6642.0, 2300.0) == "6642 ± 2300"
    assert view.flux_text(0.5234, 0.031) == "0.523 ± 0.031"
    assert view.flux_text(1151.0, 19.0) == "1151 ± 19" and view.flux_text(649.7, 8.4) == "649.7 ± 8.4"
    assert view.flux_text(822.0) == "822.0" and view.flux_text(0.001234) == "0.001234"
    assert view.flux_text(2800.0, 5.0, upper=True) == "< 2800"  # a limit has no error
    assert view.flux_text(2.5e7, 1e6) == "25000000 ± 1000000"  # still no exponent for huge values
    assert "e" not in view.flux_text(3e-9, 1e-10)
    for text in (view.flux_text(1.608e4, 2.1e2), view.flux_text(4675.0, 9.6e2), view.flux_text(5e-3, 2e-4)):
        assert "e+" not in text and "e-" not in text


def test_no_table_number_uses_scientific_notation() -> None:
    assert view.number(0.00001234) == "0.00001234" and view.number(1.1e-12) == "0.0000000000011"
    assert (
        view.number(12345.678) == "12346"
        and view.number(25_000_000.0) == "25000000"
        and view.number(0.0) == "0"
    )
    assert view.number(6249.4) == "6249" and view.number(0.5) == "0.5" and view.number(None) == "–"
    assert view.with_errors(2.99e-4, 2.3e-5, 1.4e-5, 3) == "0.000299 (-0.000023 / +0.000014)"
    assert view.with_errors(1.1e-12, 1.1e-12, 1.1e-12, 3) == "0.0000000000011 ± 0.0000000000011"
    fit = {
        "kind": "assumed_radius", "component": "cold", "status": "ok", "chi2": 145.0, "dof": 15,
        "message": None,
        "temperature_k": 31.1, "temperature_err_lo_k": 1.0, "temperature_err_hi_k": 1.1,
        "radius_au": 97.2, "radius_err_lo_au": 6.3, "radius_err_hi_au": 6.2,
        "fractional_luminosity": 1.1e-12, "fractional_luminosity_err_lo": 1.1e-12,
        "fractional_luminosity_err_hi": 3e-13,
        "dust_mass_mearth": 3.77e-9, "dust_mass_err_lo_mearth": 1e-9, "dust_mass_err_hi_mearth": 2e-9,
    }  # fmt: skip
    detail = {"sed_fits": [fit]}
    for value in view.fit_rows(detail)[0].values():
        assert "e-" not in value and "e+" not in value, value


def test_fractional_luminosity_is_shown_in_units_of_1e_minus_6() -> None:
    from avalanchedb.dashboard.labels import exponent_for, header, label_with_unit

    fit = {
        "kind": "free", "component": "cold", "status": "ok", "chi2": 30.0, "dof": 14, "message": None,
        "temperature_k": 49.0, "temperature_err_lo_k": 2.7, "temperature_err_hi_k": 2.4,
        "radius_au": 39.6, "radius_err_lo_au": 3.7, "radius_err_hi_au": 4.7,
        "fractional_luminosity": 2.99e-4, "fractional_luminosity_err_lo": 2.3e-5,
        "fractional_luminosity_err_hi": 1.4e-5, "dust_mass_mearth": None,
        "dust_mass_err_lo_mearth": None, "dust_mass_err_hi_mearth": None,
    }  # fmt: skip
    row = view.blackbody_rows({"sed_fits": [fit]})[0]
    assert row["f_d (×10⁻⁶)"] == "299 (-23 / +14)"  # the database keeps 2.99e-4
    disk = {"is_primary": True, "method": "literature", "component": "cold", "bibcode": "2017MNRAS"}
    resolved = fit | {
        "kind": "resolved_radius", "temperature_k": 55.0, "radius_au": 82.0,
        "fractional_luminosity": 1.333e-5, "fractional_luminosity_err_lo": 1e-6,
        "fractional_luminosity_err_hi": 2e-6, "dust_mass_mearth": 0.025,
    }  # fmt: skip
    assumed = resolved | {"kind": "assumed_radius", "temperature_k": 99.0, "radius_au": 120.0}

    def shown(*fits: dict) -> dict[str, str]:
        return dict(view.disk_rows({"disks": [disk], "sed_fits": list(fits)}))

    # the dust model at the resolved radius comes first, whatever the order the fits are stored in
    rows = shown(assumed, fit, resolved | {"component": "inner", "temperature_k": 350.0}, resolved)
    assert rows["Disk values from"] == "Resolved radius (dust model)"
    assert rows["Fractional luminosity (×10⁻⁶)"] == "13.3 (-1 / +2)"
    assert rows["Dust temperature (K)"].startswith("55 ") and rows["Belt radius (au)"].startswith("82 ")
    assert rows["Dust mass (M⊕)"] == "0.025" and rows["Source"] == "literature (2017MNRAS)"
    # without it (or when it failed) the modified blackbody; never the assumed-radius model
    for fits in ([assumed, fit], [assumed, resolved | {"status": "too_few_points"}, fit]):
        rows = shown(*fits)
        assert rows["Disk values from"] == "Modified blackbody"
        assert rows["Dust temperature (K)"].startswith("49 ") and rows["Dust mass (M⊕)"] == "–"
        assert rows["Blackbody radius (au)"].startswith("39.6 ")
    rows = shown(assumed)
    assert rows["Disk values from"] == rows["Dust temperature (K)"] == rows["Blackbody radius (au)"] == "–"
    # a fixed unit: even values of order 0.01 are shown as thousands of 1e-6, so tables and plots agree
    assert exponent_for("disk_fractional_luminosity", [0.01, 0.02]) == -6
    assert header("disk_fractional_luminosity") == "Disk fractional luminosity (×10⁻⁶)"
    assert label_with_unit("disk_fractional_luminosity") == "Disk fractional luminosity (×10⁻⁶)"
    assert exponent_for("distance_pc", [10.0]) == 0 and header("distance_pc") == "Distance (pc)"


def test_group_table_scales_fractional_luminosity_but_not_other_columns() -> None:
    from avalanchedb.dashboard import group

    assert group.table_cell("disk_fractional_luminosity", 1.333e-5) == "13.33"
    assert group.table_cell("disk_fractional_luminosity", None) == "–"
    assert (
        group.table_cell("distance_pc", 17.35) == "17.35"
        and group.table_cell("moving_group", "field") == "field"
    )
    table = group.star_table(
        [{"main_id": "HD 1", "disk_fractional_luminosity": 2.5e-4}], ["disk_fractional_luminosity"]
    )
    head = [th.children for th in table.children.children[0].children.children]
    cells = [td.children for td in table.children.children[1].children[0].children]
    assert head == ["Name", "Disk fractional luminosity (×10⁻⁶)"] and cells[1] == "250"


def test_scatter_shows_fractional_luminosity_in_its_fixed_unit() -> None:
    from avalanchedb.dashboard import group

    points = {
        "main_id": ["a", "b"],
        "distance_pc": [10.0, 20.0],
        "disk_fractional_luminosity": [0.002, 0.004],
    }
    figure, _ = group.scatter_figure(points, "distance_pc", "disk_fractional_luminosity", None, {})
    assert figure.layout.yaxis.title.text == "Disk fractional luminosity (×10⁻⁶)"
    assert list(figure.data[0].y) == pytest.approx([2000.0, 4000.0])  # not rescaled to milli-units
