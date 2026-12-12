"""The dashboard: a single-star page (`/`), a sample page (`/sample`, see `group_page.py`), an administration
page (`/admin`, `admin_page.py`) and a sign-in page (`/login`, `account.py`).

The star page looks a star up, shows its parameters, SED and fits, and starts slow jobs.

The page shows nothing it cannot get from the API (`avalanchedb.api`). The star is part of the address
(`?star=HD%2010647`), so a page can be bookmarked or shared. Slow work runs as an API job; the page polls it
and reloads the star when it finishes.

    uv run python -m avalanchedb.dashboard        # :8050; API: AVALANCHEDB_API_URL (default :8000)
"""

import json
import os
import re
import secrets
from collections.abc import Callable
from datetime import timedelta
from urllib.parse import parse_qs, quote

from dash import Dash, Input, Output, State, ctx, dcc, html, no_update

from avalanchedb.dashboard import account, admin_page, group_page, view
from avalanchedb.dashboard.client import ApiClient, ApiError
from avalanchedb.dashboard.figures import FIT_COLOURS, sed_figure
from avalanchedb.deployment import LOOPBACK, SlidingWindow, is_public, requests_per_minute

MAX_REQUEST_BYTES = 2_000_000  # the largest thing sent is a pasted list of names

JOB_ACTIONS = {"btn-fetch": "fetch", "btn-refresh": "refresh", "btn-fit": "fit"}
JOB_WORDS = {"fetch": "Fetching", "refresh": "Refreshing the catalogs of", "fit": "Fitting the SED of"}
POLL_MILLISECONDS = 1500
API_CHECK_MILLISECONDS = 8000


SITE_NAME = "Avalanche"
SITE_TAGLINE = "The avalanche has already started. It is too late for the pebbles to vote."


def page_name(pathname: str | None) -> str:
    """Which page an address shows: single, sample, admin or login (the old "/group" is the sample)."""
    path = (pathname or "/").rstrip("/")
    return {"/sample": "sample", "/group": "sample", "/admin": "admin", "/login": "login"}.get(path, "single")


def star_from_search(search: str | None) -> str | None:
    """The star name in a page address's query string ("?star=HD%2010647"), or None."""
    values = parse_qs((search or "").lstrip("?")).get("star", [])
    return values[0].strip() or None if values else None


def table(
    rows: list[dict[str, str]], row_class: Callable[[dict[str, str]], str | None] | None = None
) -> html.Div:
    """A plain table (scrolls sideways on a narrow screen); an empty message for no rows.

    `row_class` gives a CSS class for a row ("dim" fades it, "bad" turns it red) from its values."""
    if not rows:
        return html.P("Nothing stored yet.", className="muted")
    head = html.Thead(html.Tr([html.Th(name) for name in rows[0]]))
    body = html.Tbody(
        [
            html.Tr(
                [html.Td(value) for value in row.values()], className=row_class(row) if row_class else None
            )
            for row in rows
        ]
    )
    return html.Div(html.Table([head, body]), className="scroll")


def photometry_row_class(row: dict[str, str]) -> str | None:
    """Points the fit did not use are shown in a fainter colour."""
    return "dim" if row.get("used in fit") == "no" else None


def catalog_row_class(row: dict[str, str]) -> str | None:
    """Catalogs with no match are faded, and ones that failed are red."""
    return {"no match": "dim", "error": "bad"}.get(row.get("status", ""))


def key_values(rows: list[tuple[str, str]]) -> html.Dl:
    return html.Dl([part for label, text in rows for part in (html.Dt(label), html.Dd(text))])


def disk_view(detail: dict) -> html.Dl | html.P:
    rows = view.disk_rows(detail)
    return key_values(rows) if rows else html.P("No disk stored.", className="muted")


def job_message(job: dict) -> tuple[str, str]:
    """(class, text) describing a job for the status line."""
    word = JOB_WORDS.get(job["action"], job["action"])
    if job["status"] == "failed":
        return "error", f"The job failed: {job['message']}"
    if job["status"] == "done":
        return "ok", f"Finished: {job['message'] or job['action']}."
    detail = job.get("progress") or "this can take a few minutes"
    return "busy", f"{word} {job['name']}… {detail}."


def filter_notice(detail: dict) -> html.Div | None:
    """A notice naming the photometry bands that have no filter, so the fit used one wavelength for them."""
    missing = detail.get("filter_warnings") or []
    if not missing:
        return None
    return html.Div(
        f"No filter curve for {', '.join(missing)}: the fit compares the model at the band's wavelength "
        "instead of integrating it over the filter. Add the filters to config/filters.yaml and run "
        "scripts/fetch_filters.py.",
        className="notice",
    )


def render_star(api: ApiClient, search: str | None) -> tuple:
    """Everything the page shows for the star in `search`, in the order of `show_star`'s outputs.

    (name box, message, content hidden, fetch / refresh / fit buttons hidden, then the summary, disk, fits,
    observations, photometry and catalog sections, the titles of the last two (they carry the counts), and
    the SED curves.) An unknown star offers the fetch button only; a star without a fit shows its photometry
    and offers the re-fit button. Only an administrator sees the job buttons.
    """
    name = star_from_search(search)
    sections = (no_update,) * 8
    can_write = api.role() == "admin"  # only administrators fetch, refresh and re-fit
    if name is None:
        hint = html.P("Enter a star name to see what the database holds about it.", className="muted")
        return "", hint, True, True, True, True, *sections, None
    try:
        detail = api.star(name)
        if detail is None:
            notice = html.Div(
                f"{name} is not in the database yet."
                + (" Fetching it queries SIMBAD and every catalog." if can_write else ""),
                className="notice",
            )
            return name, notice, True, not can_write, True, True, *sections, None
        curves = api.sed(detail["star"]["main_id"])
    except ApiError as error:
        return name, html.Div(str(error), className="notice error"), True, True, True, True, *sections, None
    points = curves["points"] if curves else view.points_from_photometry(detail["photometry"])
    no_fit = None if curves else html.P("No SED fit yet. Use “Re-fit SED”.", className="muted")
    return (
        name, filter_notice(detail), False, True, not can_write, not can_write,
        key_values(view.summary_rows(detail)),
        disk_view(detail),
        fit_tables(detail, no_fit),
        table(view.observation_rows(detail)),
        table(view.photometry_rows(points), photometry_row_class),
        table(view.catalog_rows(detail), catalog_row_class),
        f"Photometry ({len(points)} points)",
        f"Catalog queries ({len(detail['catalog_fetches'])})",
        curves,
    )  # fmt: skip


def star_json(api: ApiClient, search: str | None) -> tuple[str, str] | None:
    """The file name and text of everything stored about the star in `search`: its database record (star,
    disk, fits, observations, photometry, catalog queries) and, when it has been fitted, the SED curves.
    None when no star is chosen, it is not in the database or the API cannot be reached."""
    name = star_from_search(search)
    if name is None:
        return None
    try:
        detail = api.star(name)
        if detail is None:
            return None
        main_id = detail["star"]["main_id"]
        curves = api.sed(main_id)
    except ApiError:
        return None
    detail = {key: value for key, value in detail.items() if key != "aliases"}  # one name: the database's
    text = json.dumps({"record": detail, "sed_curves": curves}, indent=2, allow_nan=False, default=str)
    return f"{re.sub(r'[^A-Za-z0-9._-]+', '_', main_id).strip('_') or 'star'}.json", text


def fit_tables(detail: dict, no_fit: html.P | None) -> html.Div:
    """The SED fits as two tables with their own headers: the modified blackbody, then the dust-model fits
    (assumed and resolved radius). A star without a fit shows `no_fit`; a missing kind shows a short note."""
    if not detail["sed_fits"]:
        return html.Div(no_fit or table([]))
    blackbody, dust = view.blackbody_rows(detail), view.fit_rows(detail)
    return html.Div(
        [
            html.H3("Modified blackbody"),
            table(blackbody) if blackbody else html.P("Not fitted.", className="muted"),
            html.H3("Dust model (artefact)"),
            table(dust) if dust else html.P("Not fitted.", className="muted"),
        ]
    )


def step_job(
    api: ApiClient, triggered: str | None, search: str | None, job: dict | None, reloads: int | None
):
    """One step of the job loop, in the order of `run_jobs`' outputs: (job, polling stopped, reload counter,
    status line). A button starts a job for the star in `search`; a poll tick updates the running job, and a
    finished job bumps the reload counter so the page shows the new data."""
    try:
        if triggered in JOB_ACTIONS:
            name = star_from_search(search)
            if name is None:
                return no_update, no_update, no_update, no_update
            job = api.start_job(JOB_ACTIONS[triggered], name)
        elif job is not None:
            job = api.job(job["id"]) or {**job, "status": "failed", "message": "the API forgot this job"}
        else:
            return None, True, no_update, None
    except ApiError as error:
        return None, True, no_update, html.Div(str(error), className="notice error")
    kind, text = job_message(job)
    finished = job["status"] in ("done", "failed")
    reload = (reloads or 0) + 1 if job["status"] == "done" else no_update
    return job, finished, reload, html.Div(text, className=f"notice {kind}")


def _limit_requests(app: Dash, per_minute: int) -> None:
    """Answer 429 to an address that sends more than `per_minute` requests (this machine is not limited)."""
    from flask import request

    window = SlidingWindow(per_minute, 60)

    @app.server.before_request
    def limit():  # noqa: ANN202
        address = request.remote_addr or "unknown"
        # the page's own code and style files are many and cheap
        cheap = request.path.startswith(("/_dash-component-suites/", "/assets/"))
        if address not in LOOPBACK and not cheap and not window.add(address):
            return "too many requests; wait a minute", 429, {"Retry-After": "60"}
        return None


def create_dash_app(client: ApiClient | None = None) -> Dash:
    """Build the page. `client` talks to the API (replaced by a fake in tests)."""
    api = client or ApiClient()
    app = Dash(__name__, title=SITE_NAME)
    # the key signs each visitor's session cookie (which holds their API session token); without
    # AVALANCHEDB_SECRET_KEY it is random, and everyone has to sign in again when the dashboard restarts
    app.server.secret_key = os.environ.get("AVALANCHEDB_SECRET_KEY") or secrets.token_hex(32)
    app.server.permanent_session_lifetime = timedelta(hours=account.SESSION_HOURS)
    app.server.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    if is_public() and (limit := requests_per_minute()):
        _limit_requests(app, limit)

    fit_options = [{"label": view.FIT_LABELS[kind], "value": kind} for kind in FIT_COLOURS]
    app.layout = html.Div(
        [
            dcc.Location(id="url", refresh=False),
            dcc.Store(id="job"),
            dcc.Store(id="signed-in", data=0),
            dcc.Store(id="reload", data=0),
            dcc.Store(id="curves"),
            dcc.Interval(id="api-check", interval=API_CHECK_MILLISECONDS),
            dcc.Interval(id="poll", interval=POLL_MILLISECONDS, disabled=True),
            html.Header(
                [
                    html.Div([html.H1(SITE_NAME), html.P(SITE_TAGLINE, className="muted")]),
                    html.Nav(
                        [
                            dcc.Link("Single", href="/", id="nav-star"),
                            dcc.Link("Sample", href="/sample", id="nav-sample"),
                            dcc.Link(
                                "Administration", href="/admin", id="nav-admin", style={"display": "none"}
                            ),
                            dcc.Link("Sign in", href="/login", id="nav-login"),
                            html.Span(id="user-box", className="muted"),
                            html.Button("Sign out", id="logout", n_clicks=0, className="small", hidden=True),
                        ]
                    ),
                ],
                className="top",
            ),
            html.Div(
                [
                    html.Div(
                        [
                            dcc.Input(
                                id="name",
                                type="text",
                                debounce=False,
                                n_submit=0,
                                placeholder="Star name, e.g. HD 10647 or tau Cet",
                                className="name-input",
                            ),
                            html.Button("Look up", id="lookup", n_clicks=0, className="primary"),
                        ],
                        className="search",
                    ),  # fmt: skip
                    html.Div(
                        [
                            html.Button(
                                "Fetch from catalogs",
                                id="btn-fetch",
                                n_clicks=0,
                                className="primary",
                                hidden=True,
                            ),
                            html.Button("Refresh catalogs", id="btn-refresh", n_clicks=0, hidden=True),
                            html.Button("Re-fit SED", id="btn-fit", n_clicks=0, hidden=True),
                            html.Button("Download JSON", id="btn-json", n_clicks=0, hidden=True),
                            dcc.Download(id="json-download"),
                        ],
                        className="actions",
                    ),
                    html.Div(id="message"),
                    html.Div(id="job-status"),
                    html.Main(
                        [
                            html.Section(
                                [
                                    html.H2("Star"),
                                    html.Div(id="summary"),
                                    html.H3("Disk"),
                                    html.Div(id="disk"),
                                ],
                                className="card two-columns",
                            ),
                            html.Section(
                                [
                                    html.H2("Spectral energy distribution"),
                                    dcc.Checklist(
                                        id="shown-fits",
                                        options=fit_options,
                                        value=list(FIT_COLOURS),
                                        inline=True,
                                        className="checklist",
                                    ),
                                    dcc.Graph(id="sed", config={"displaylogo": False}, className="sed"),
                                ],
                                className="card",
                            ),
                            html.Section([html.H2("SED fits"), html.Div(id="fits")], className="card"),
                            html.Section(
                                [html.H2("Resolved disk observations"), html.Div(id="observations")],
                                className="card",
                            ),
                            # long tables start closed; the summary line is the button that opens them
                            html.Details(
                                [
                                    html.Summary("Photometry", id="photometry-title"),
                                    html.Div(id="photometry"),
                                ],
                                className="card collapsible",
                            ),
                            html.Details(
                                [
                                    html.Summary("Catalog queries", id="catalogs-title"),
                                    html.Div(id="catalogs"),
                                ],
                                className="card collapsible",
                            ),
                        ],
                        id="content",
                        hidden=True,
                    ),  # fmt: skip
                ],
                id="page-star",
                className="star-page",
            ),
            html.Div(id="api-banner"),
            group_page.layout(),
            admin_page.layout(),
            account.layout(),
        ],
        className="page",
    )

    @app.callback(
        Output("page-star", "hidden"),
        Output("page-sample", "hidden"),
        Output("page-admin", "hidden"),
        Output("page-login", "hidden"),
        Output("nav-star", "className"),
        Output("nav-sample", "className"),
        Output("nav-admin", "className"),
        Output("nav-login", "className"),
        Input("url", "pathname"),
    )
    def choose_page(pathname: str | None):  # noqa: ANN202
        page = page_name(pathname)
        pages = ("single", "sample", "admin", "login")
        return (
            *[page != name for name in pages],
            *["current" if page == name else "" for name in pages],
        )

    @app.callback(
        Output("btn-json", "hidden"),
        Input("url", "pathname"),
        Input("signed-in", "data"),
    )
    def show_download(_pathname: str | None, _signed_in: object) -> bool:
        return api.role() == "guest"  # downloads are for signed-in users

    @app.callback(Output("api-banner", "children"), Input("api-check", "n_intervals"))
    def check_api(_ticks: int | None):  # noqa: ANN202
        """A warning across the page whenever the API cannot be reached (nothing else would work)."""
        try:
            api.health()
        except ApiError as error:
            if is_public():  # visitors cannot start anything, and need no internal addresses
                text = "The database service is not answering. Please try again in a few minutes."
            else:
                text = f"{error}. Start it with: uv run uvicorn avalanchedb.api:create_default_app --factory"
            return html.Div(text, className="notice error")
        return None

    group_page.register(app, api)
    admin_page.register(app, api)
    account.register(app, api)

    @app.callback(
        Output("url", "search"),
        Input("lookup", "n_clicks"),
        Input("name", "n_submit"),
        State("name", "value"),
        prevent_initial_call=True,
    )
    def go_to_star(_clicks: int, _submitted: int, value: str | None) -> str:
        name = (value or "").strip()
        return f"?star={quote(name)}" if name else no_update

    @app.callback(
        Output("name", "value"),
        Output("message", "children"),
        Output("content", "hidden"),
        Output("btn-fetch", "hidden"),
        Output("btn-refresh", "hidden"),
        Output("btn-fit", "hidden"),
        Output("summary", "children"),
        Output("disk", "children"),
        Output("fits", "children"),
        Output("observations", "children"),
        Output("photometry", "children"),
        Output("catalogs", "children"),
        Output("photometry-title", "children"),
        Output("catalogs-title", "children"),
        Output("curves", "data"),
        Input("url", "search"),
        Input("reload", "data"),
        Input("signed-in", "data"),
    )
    def show_star(search: str | None, _reload: int, _signed_in: object):  # noqa: ANN202
        return render_star(api, search)

    @app.callback(
        Output("json-download", "data"),
        Input("btn-json", "n_clicks"),
        State("url", "search"),
        prevent_initial_call=True,
    )
    def download_json(_clicks: int, search: str | None):  # noqa: ANN202
        found = star_json(api, search)
        return no_update if found is None else dcc.send_string(found[1], found[0])

    @app.callback(Output("sed", "figure"), Input("curves", "data"), Input("shown-fits", "value"))
    def draw_sed(curves: dict | None, shown: list[str] | None):  # noqa: ANN202
        return sed_figure(curves, tuple(shown or ()))

    @app.callback(
        Output("job", "data"),
        Output("poll", "disabled"),
        Output("reload", "data"),
        Output("job-status", "children"),
        Input("btn-fetch", "n_clicks"),
        Input("btn-refresh", "n_clicks"),
        Input("btn-fit", "n_clicks"),
        Input("poll", "n_intervals"),
        State("url", "search"),
        State("job", "data"),
        State("reload", "data"),
        prevent_initial_call=True,
    )
    def run_jobs(_fetch, _refresh, _fit, _ticks, search, job, reloads):  # noqa: ANN001, ANN202
        return step_job(api, ctx.triggered_id, search, job, reloads)

    return app
