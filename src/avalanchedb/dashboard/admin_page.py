"""The administration page (administrators only): batch jobs, ingesting a paper or catalogue, and surveys.

Layout and Dash callbacks only; the logic is in `avalanchedb.dashboard.batch`. Every action here goes through
the API, which checks the role again: hiding this page from other visitors is a convenience, not the
protection.
"""

from dash import Dash, Input, Output, State, dcc, html, no_update

from avalanchedb.dashboard import batch
from avalanchedb.dashboard.client import ApiClient, ApiError
from avalanchedb.dashboard.surveys_box import label as survey_label

POLL_MILLISECONDS = 2000  # how often a running batch's table is refreshed


def on_admin_page(pathname: str | None) -> bool:
    return (pathname or "/").rstrip("/") == "/admin"


def job_card(prefix: str) -> list:
    """The message, summary and job table that follow a start button; `prefix` makes the ids."""
    return [
        html.Div(id=f"{prefix}-message"),
        html.Div(id=f"{prefix}-summary", className="muted"),
        html.Div(id=f"{prefix}-table"),
        dcc.Store(id=f"{prefix}-ids", data=[]),
        dcc.Interval(id=f"{prefix}-poll", interval=POLL_MILLISECONDS, disabled=True),
    ]


def layout() -> html.Div:
    return html.Div(
        [
            html.Div(id="a-gate"),
            html.Div(
                [
                    html.Section(
                        [
                            html.H2("Batch jobs"),
                            html.P(
                                "Fetch new stars, refresh their catalogs or re-fit their SEDs, several at a "
                                "time. "
                                "Type or paste names (one per line), or use the stars of a survey. "
                                "“Cache days” applies to refreshes only: catalogs fetched within that many "
                                "days "
                                "are kept (blank: the server's default).",
                                className="muted",
                            ),
                            dcc.Textarea(
                                id="a-batch-names",
                                placeholder="HD 10647" + chr(10) + "HD 207129",
                                className="batch-names",
                            ),
                            html.Div(
                                [
                                    dcc.Dropdown(
                                        id="a-batch-action",
                                        options=batch.ACTIONS,
                                        value="fetch",
                                        clearable=False,
                                        className="batch-action",
                                    ),
                                    dcc.Input(
                                        id="a-batch-age",
                                        type="text",
                                        debounce=True,
                                        className="bound",
                                        placeholder="cache days",
                                    ),
                                    dcc.Dropdown(
                                        id="a-batch-survey", placeholder="a survey's stars…", className="wide"
                                    ),
                                    html.Button(
                                        "Use survey stars", id="a-batch-fill", n_clicks=0, className="small"
                                    ),
                                    html.Button(
                                        "Start batch", id="a-batch-start", n_clicks=0, className="primary"
                                    ),
                                ],
                                className="filter-row",
                            ),
                            *job_card("a-batch"),
                        ],
                        className="card",
                    ),
                    html.Section(
                        [
                            html.H2("Ingest a paper or catalogue"),
                            html.P(
                                "Take what one paper or one catalogue says about a list of stars. A star "
                                "that is not in the database is fetched first, and every star is re-fitted "
                                "afterwards. A paper without a stored table is downloaded from arXiv and "
                                "read by Claude Code, which must be installed and signed in; check the "
                                "table it writes in data/papers/. A survey, if chosen, "
                                "gets each star with this source's bibcode.",
                                className="muted",
                            ),
                            html.Div(
                                [
                                    dcc.RadioItems(
                                        id="a-ing-kind",
                                        options=[
                                            {"label": "Paper", "value": "paper"},
                                            {"label": "Catalogue", "value": "catalog"},
                                        ],
                                        value="paper",
                                        inline=True,
                                        className="checklist",
                                    ),
                                    dcc.Dropdown(
                                        id="a-ing-source", placeholder="choose a source…", className="wide"
                                    ),
                                    dcc.Input(
                                        id="a-ing-bibcode",
                                        type="text",
                                        debounce=True,
                                        placeholder="or a paper's bibcode",
                                        className="name-input",
                                    ),
                                ],
                                className="filter-row",
                            ),
                            dcc.Textarea(
                                id="a-ing-names",
                                placeholder="HD 10647" + chr(10) + "HD 207129",
                                className="batch-names",
                            ),
                            html.Div(
                                [
                                    dcc.Dropdown(
                                        id="a-ing-survey",
                                        placeholder="add to a survey (optional)…",
                                        className="wide",
                                    ),
                                    html.Button(
                                        "Start ingest", id="a-ing-start", n_clicks=0, className="primary"
                                    ),
                                ],
                                className="filter-row",
                            ),
                            *job_card("a-ing"),
                        ],
                        className="card",
                    ),
                    html.Section(
                        [
                            html.H2("Surveys"),
                            html.P(
                                "Name a sample by its first author and year (Marshall+2026), or by its own "
                                "name as the alias. A subset names its parent survey: DEBRIS in full, and "
                                "its A-star, "
                                "FGK-star and M-star papers as subsets. Saving a new survey also adds "
                                "the stored stars "
                                "named in the box below.",
                                className="muted",
                            ),
                            html.Div(
                                [
                                    dcc.Input(
                                        id="a-sv-key",
                                        type="text",
                                        placeholder="key, e.g. Marshall+2026",
                                        debounce=True,
                                    ),
                                    dcc.Input(
                                        id="a-sv-alias",
                                        type="text",
                                        placeholder="alias, e.g. DEBRIS",
                                        debounce=True,
                                    ),
                                    dcc.Input(
                                        id="a-sv-name", type="text", placeholder="full name", debounce=True
                                    ),
                                ],
                                className="filter-row",
                            ),
                            html.Div(
                                [
                                    dcc.Input(
                                        id="a-sv-bibcodes",
                                        type="text",
                                        placeholder="bibcodes, separated by commas",
                                        debounce=True,
                                        className="name-input",
                                    ),
                                    dcc.Dropdown(id="a-sv-parent", placeholder="part of…", className="wide"),
                                    html.Button(
                                        "Save survey", id="a-sv-save", n_clicks=0, className="primary"
                                    ),
                                ],
                                className="filter-row",
                            ),
                            html.Div(id="a-sv-message"),
                            html.H3("Add stored stars to a survey"),
                            html.Div(
                                [
                                    dcc.Dropdown(id="a-sv-target", placeholder="survey…", className="wide"),
                                    dcc.Input(
                                        id="a-sv-member-bibcode",
                                        type="text",
                                        placeholder="paper bibcode (optional)",
                                        debounce=True,
                                    ),
                                    html.Button("Add stars", id="a-sv-add", n_clicks=0),
                                ],
                                className="filter-row",
                            ),
                            dcc.Textarea(id="a-sv-names", className="batch-names"),
                            html.Div(id="a-sv-add-message"),
                        ],
                        className="card",
                    ),
                ],
                id="a-content",
                hidden=True,
            ),
        ],
        id="page-admin",
        className="admin-page",
        hidden=True,
    )


def register(app: Dash, api: ApiClient) -> None:
    """Add the administration page's callbacks to `app`."""

    @app.callback(
        Output("a-content", "hidden"),
        Output("a-gate", "children"),
        Output("a-batch-survey", "options"),
        Output("a-ing-survey", "options"),
        Output("a-sv-parent", "options"),
        Output("a-sv-target", "options"),
        Output("a-ing-source", "options"),
        Input("url", "pathname"),
        Input("signed-in", "data"),
        Input("a-sv-message", "children"),
        Input("a-sv-add-message", "children"),
    )
    def open_page(pathname: str | None, _signed_in: object, _saved: object, _added: object):  # noqa: ANN202
        """Show the page to administrators only, and fill its menus (surveys, catalogues, papers)."""
        if not on_admin_page(pathname):
            return (no_update,) * 7
        role = api.role()
        if role != "admin":
            who = (
                "Sign in as an administrator to use this page." if role == "guest" else "Administrators only."
            )
            return True, html.Div(who, className="notice"), [], [], [], [], []
        surveys = [{"label": survey_label(s), "value": s["key"]} for s in api.surveys()]
        every = [
            {"label": s["key"] + (f" ({s['alias']})" if s.get("alias") else ""), "value": s["key"]}
            for s in api.surveys()
        ]
        return False, None, surveys, every, every, every, ingest_options(api, "paper")

    def ingest_options(client: ApiClient, kind: str) -> list[dict[str, str]]:
        try:
            sources = client.ingest_sources()
        except ApiError:
            return []
        if kind == "catalog":
            return [{"label": f"{c['name']} ({c['key']})", "value": c["key"]} for c in sources["catalogs"]]
        return [{"label": p["key"], "value": p["key"]} for p in sources["papers"]]

    @app.callback(
        Output("a-ing-source", "options", allow_duplicate=True),
        Input("a-ing-kind", "value"),
        prevent_initial_call=True,
    )
    def change_source_kind(kind: str):  # noqa: ANN202
        return ingest_options(api, kind)

    @app.callback(
        Output("a-batch-names", "value"),
        Output("a-batch-message", "children", allow_duplicate=True),
        Input("a-batch-fill", "n_clicks"),
        State("a-batch-survey", "value"),
        prevent_initial_call=True,
    )
    def fill_batch_names(_clicks: int, survey: str | None):  # noqa: ANN202
        names, message = batch.names_from_survey(api, survey)
        return (names or no_update), html.Div(message, className="notice" if names else "notice error")

    @app.callback(
        Output("a-batch-ids", "data"),
        Output("a-batch-message", "children"),
        Output("a-batch-poll", "disabled"),
        Input("a-batch-start", "n_clicks"),
        State("a-batch-action", "value"),
        State("a-batch-names", "value"),
        State("a-batch-age", "value"),
        prevent_initial_call=True,
    )
    def start_batch(_clicks: int, action: str | None, names: str | None, age: str | None):  # noqa: ANN202
        kind, text, ids = batch.start_batch(api, action, names, age)
        notice = html.Div(text, className=f"notice {kind}")
        return (ids, notice, not ids) if ids else (no_update, notice, no_update)

    @app.callback(
        Output("a-ing-ids", "data"),
        Output("a-ing-message", "children"),
        Output("a-ing-poll", "disabled"),
        Input("a-ing-start", "n_clicks"),
        State("a-ing-kind", "value"),
        State("a-ing-source", "value"),
        State("a-ing-bibcode", "value"),
        State("a-ing-names", "value"),
        State("a-ing-survey", "value"),
        prevent_initial_call=True,
    )
    def start_ingest(_clicks: int, kind, source, bibcode, names, survey):  # noqa: ANN001, ANN202
        result_kind, text, ids = batch.start_ingest(api, kind, source, bibcode, names, survey)
        notice = html.Div(text, className=f"notice {result_kind}")
        return (ids, notice, not ids) if ids else (no_update, notice, no_update)

    for prefix in ("a-batch", "a-ing"):

        @app.callback(
            Output(f"{prefix}-table", "children"),
            Output(f"{prefix}-summary", "children"),
            Output(f"{prefix}-poll", "disabled", allow_duplicate=True),
            Input(f"{prefix}-poll", "n_intervals"),
            Input(f"{prefix}-ids", "data"),
            prevent_initial_call=True,
        )
        def show_jobs(_ticks: int, ids: list[str] | None):  # noqa: ANN202
            """Update a job table; polling stops once every job in it has finished."""
            try:
                jobs = batch.batch_jobs(api, ids)
            except ApiError as error:
                return html.Div(str(error), className="notice error"), "", no_update
            return batch.job_table(jobs), batch.summary_text(jobs), all(batch.is_finished(j) for j in jobs)

    @app.callback(
        Output("a-sv-message", "children"),
        Input("a-sv-save", "n_clicks"),
        State("a-sv-key", "value"),
        State("a-sv-alias", "value"),
        State("a-sv-name", "value"),
        State("a-sv-bibcodes", "value"),
        State("a-sv-parent", "value"),
        State("a-sv-names", "value"),
        State("a-sv-member-bibcode", "value"),
        prevent_initial_call=True,
    )
    def save_survey(_clicks: int, key, alias, name, bibcodes, parent, stars, bibcode):  # noqa: ANN001, ANN202
        kind, text = batch.save_survey(api, key, alias, name, bibcodes, parent, stars, bibcode)
        return html.Div(text, className=f"notice {kind}")

    @app.callback(
        Output("a-sv-add-message", "children"),
        Input("a-sv-add", "n_clicks"),
        State("a-sv-target", "value"),
        State("a-sv-names", "value"),
        State("a-sv-member-bibcode", "value"),
        prevent_initial_call=True,
    )
    def add_stars(_clicks: int, survey, names, bibcode):  # noqa: ANN001, ANN202
        kind, text = batch.add_survey_stars(api, survey, names, bibcode)
        return html.Div(text, className=f"notice {kind}")
