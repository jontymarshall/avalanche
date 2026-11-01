import pytest
from dash import no_update
from fastapi.testclient import TestClient
from test_api import InlineExecutor, nothing_found, resolver
from test_sed import GRID, make_star

from stardb.api import create_app
from stardb.dashboard import view
from stardb.dashboard.app import create_dash_app, job_message, render_star, star_from_search, step_job
from stardb.dashboard.client import ApiClient, ApiError
from stardb.dashboard.figures import sed_figure
from stardb.db import init_db, make_engine, make_session_factory
from stardb.jobs import JobManager
from stardb.models import Alias, Star
from stardb.sed.fit import fit_star_sed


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
        raise ApiError("cannot reach the stardb API at nowhere")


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


# --- the page for a fitted star ---


def test_page_for_a_fitted_star(api, fitted) -> None:  # noqa: ANN001
    result = render_star(api, "?star=hd 1")
    name, message, content_hidden, fetch_hidden, refresh_hidden, fit_hidden, *sections, curves = result
    assert name == "hd 1" and message is None and content_hidden is False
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
    fits = view.fit_rows(detail)
    assert {row["fit"] for row in fits} >= {"Free temperature", "Assumed radius"}
    assert all(row["component"] in ("cold", "+ warm blackbody") for row in fits)
    free = next(r for r in fits if r["fit"] == "Free temperature" and r["component"] == "cold")
    assert free["T (K)"].startswith("5") and "/" in free["χ² / dof"]
    rows = view.photometry_rows(api.sed("HD 1")["points"])
    assert len(rows) == len(detail["photometry"]) and {r["used in fit"] for r in rows} == {"yes"}
    assert view.catalog_rows(detail) == [] and view.observation_rows(detail) == []


def test_figure_draws_the_chosen_fits(api, fitted) -> None:  # noqa: ANN001
    curves = api.sed("HD 1")
    names = {trace.name for trace in sed_figure(curves).data}
    assert {"Star (PHOENIX)", "Free temperature", "Free total", "Catalog photometry"} <= names
    only_free = {trace.name for trace in sed_figure(curves, ("free",)).data}
    assert "Assumed radius" not in only_free and "Free temperature" in only_free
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
