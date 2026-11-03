"""The group page: filter the stars, read them as a table, plot any column against any other, export to CSV.

Layout and Dash callbacks only; the logic (API filters, table, figures) is in `stardb.dashboard.group`.
"""

from dash import Dash, Input, Output, State, ctx, dcc, html, no_update

from stardb.dashboard import batch, group
from stardb.dashboard.client import ApiClient, ApiError
from stardb.dashboard.labels import label_with_unit

POLL_MILLISECONDS = 2000  # how often a running batch's table is refreshed

# control name -> (component id, property); the filter rows are f0_col, f0_min, f0_max, ...
CONTROLS: dict[str, tuple[str, str]] = {
    "q": ("g-q", "value"),
    "group": ("g-group", "value"),
    "only_disk": ("g-disk", "value"),
    "sort": ("g-sort", "value"),
    "desc": ("g-desc", "value"),
    "size": ("g-size", "value"),
    "columns": ("g-columns", "value"),
    "x": ("g-x", "value"),
    "y": ("g-y", "value"),
    "colour": ("g-colour", "value"),
    "log_x": ("g-logx", "value"),
    "log_y": ("g-logy", "value"),
    "hist_column": ("g-hcol", "value"),
    "bins": ("g-bins", "value"),
    "log_hist": ("g-hlog", "value"),
}
for _row in range(group.FILTER_ROWS):
    CONTROLS[f"f{_row}_col"] = (f"g-f{_row}-col", "value")
    CONTROLS[f"f{_row}_min"] = (f"g-f{_row}-min", "value")
    CONTROLS[f"f{_row}_max"] = (f"g-f{_row}-max", "value")
TABLE_CONTROLS = [
    k for k in CONTROLS if k not in ("x", "y", "colour", "log_x", "log_y", "hist_column", "bins", "log_hist")
]
FLAGS = ("only_disk", "desc", "log_x", "log_y", "log_hist")
PREFERRED = {"x": "lstar", "y": "disk_fractional_luminosity", "hist_column": "distance_pc"}


def state_from(values: dict) -> dict:
    """The controls' values as the dict `group.build_view` expects (check boxes become True / False)."""
    state = {key: values.get(key) for key in group.STATE_KEYS if key != "filters"}
    for flag in FLAGS:
        state[flag] = bool(values.get(flag))
    state["filters"] = [
        (values.get(f"f{i}_col"), values.get(f"f{i}_min"), values.get(f"f{i}_max"))
        for i in range(group.FILTER_ROWS)
    ]
    return state


def options(names: list[str]) -> list[dict[str, str]]:
    """Menu entries: the readable name and unit as the label, the column name as the value."""
    return [{"label": label_with_unit(name), "value": name} for name in names]


is_error_column = group.is_error_column  # kept here for the callers that import it from this module


def default_choice(current: str | None, preferred: str | None, names: list[str]) -> str | None:
    """Keep the current choice if it is still a column; else the preferred one; else the first column."""
    if current in names:
        return current
    return preferred if preferred in names else (names[0] if names else None)


def flag(component_id: str, label: str) -> dcc.Checklist:
    return dcc.Checklist(
        id=component_id, options=[{"label": label, "value": "on"}], value=[], className="flag"
    )


def layout() -> html.Div:
    filter_rows = [
        html.Div(
            [
                dcc.Dropdown(id=f"g-f{i}-col", placeholder="filter on column…", className="filter-column"),
                dcc.Input(id=f"g-f{i}-min", type="text", debounce=True, placeholder="min", className="bound"),
                dcc.Input(id=f"g-f{i}-max", type="text", debounce=True, placeholder="max", className="bound"),
            ],
            id=f"g-frow{i}",
            className="filter-row",
            hidden=i > 0,  # one filter to start with; "Add filter" shows the next
        )
        for i in range(group.FILTER_ROWS)
    ]
    return html.Div(
        [
            dcc.Store(id="schema"),
            dcc.Store(id="g-nfilters", data=1),
            dcc.Store(id="g-page", data=0),
            dcc.Store(id="g-total", data={"total": 0, "size": group.PAGE_SIZES[1]}),
            html.Section(
                [
                    html.H2("Filters"),
                    html.Div(
                        [
                            dcc.Input(id="g-q", type="text", debounce=True, placeholder="name contains…"),
                            dcc.Dropdown(id="g-group", placeholder="any moving group", clearable=True),
                            flag("g-disk", "only stars with a disk"),
                        ],
                        className="filter-row",
                    ),
                    *filter_rows,
                    html.Button("Add filter", id="g-add-filter", n_clicks=0, className="small"),
                ],
                className="card",
            ),
            html.Section(
                [
                    html.H2("Stars"),
                    html.Div(
                        [
                            dcc.Dropdown(
                                id="g-columns", multi=True, placeholder="columns to show", className="wide"
                            ),
                            dcc.Dropdown(id="g-sort", placeholder="sort by…", clearable=True),
                            flag("g-desc", "descending"),
                            dcc.Dropdown(
                                id="g-size",
                                options=group.PAGE_SIZES,
                                value=group.PAGE_SIZES[1],
                                clearable=False,
                                className="narrow",
                            ),
                        ],
                        className="filter-row",
                    ),
                    html.Div(id="g-status", className="muted"),
                    html.Div(id="g-table"),
                    html.Div(
                        [
                            html.Button("Previous", id="g-prev", n_clicks=0),
                            html.Button("Next", id="g-next", n_clicks=0),
                            html.Button("Download CSV", id="g-csv", n_clicks=0, className="primary"),
                            dcc.Download(id="g-download"),
                        ],
                        className="actions",
                    ),
                ],
                className="card",
            ),
            html.Section(
                [
                    html.H2("Batch jobs"),
                    html.P(
                        "Fetch new stars, refresh their catalogs or re-fit their SEDs, several at a time. "
                        "Type or paste names (one per line), or use the stars the filters above match. "
                        "“Cache days” applies to refreshes only: catalogs fetched within that many days "
                        "are kept (blank: the server's default).",
                        className="muted",
                    ),
                    dcc.Textarea(
                        id="g-batch-names", placeholder="HD 10647\nHD 207129\n…", className="batch-names"
                    ),
                    html.Div(
                        [
                            dcc.Dropdown(
                                id="g-batch-action",
                                options=batch.ACTIONS,
                                value="fetch",
                                clearable=False,
                                className="batch-action",
                            ),
                            dcc.Input(
                                id="g-batch-age",
                                type="text",
                                debounce=True,
                                className="bound",
                                placeholder="cache days",
                            ),
                            html.Button(
                                "Use filtered stars", id="g-batch-fill", n_clicks=0, className="small"
                            ),
                            html.Button("Start batch", id="g-batch-start", n_clicks=0, className="primary"),
                        ],
                        className="filter-row",
                    ),
                    html.Div(id="g-batch-message"),
                    html.Div(id="g-batch-summary", className="muted"),
                    html.Div(id="g-batch-table"),
                    dcc.Store(id="g-batch-ids", data=[]),
                    dcc.Interval(id="g-batch-poll", interval=POLL_MILLISECONDS, disabled=True),
                ],
                id="g-batch-card",
                hidden=True,  # shown by `show_batch_card` when this dashboard may start jobs
                className="card",
            ),
            html.Section(
                [
                    html.H2("Scatter plot"),
                    html.Div(
                        [
                            dcc.Dropdown(id="g-x", placeholder="x", clearable=False),
                            dcc.Dropdown(id="g-y", placeholder="y", clearable=False),
                            dcc.Dropdown(
                                id="g-colour", placeholder="colour by", value=group.NO_COLOUR, clearable=False
                            ),
                            flag("g-logx", "log x"),
                            flag("g-logy", "log y"),
                        ],
                        className="filter-row",
                    ),
                    html.P("Click a point to open that star.", className="muted"),
                    dcc.Graph(id="g-scatter", config={"displaylogo": False}, className="plot"),
                ],
                className="card",
            ),
            html.Section(
                [
                    html.H2("Histogram"),
                    html.Div(
                        [
                            dcc.Dropdown(id="g-hcol", placeholder="column", clearable=False),
                            dcc.Input(
                                id="g-bins",
                                type="text",
                                value="20",
                                debounce=True,
                                className="bound",
                                placeholder="bins",
                            ),
                            flag("g-hlog", "log x"),
                        ],
                        className="filter-row",
                    ),
                    dcc.Graph(id="g-hist", config={"displaylogo": False}, className="plot"),
                ],
                className="card",
            ),
        ],
        id="page-group",
        className="group-page",
        hidden=True,
    )


def register(app: Dash, api: ApiClient) -> None:
    """Add the group page's callbacks to `app`."""
    control_inputs = {key: Input(cid, prop) for key, (cid, prop) in CONTROLS.items()}
    control_states = {key: State(cid, prop) for key, (cid, prop) in CONTROLS.items()}

    @app.callback(Output("g-batch-card", "hidden"), Input("url", "pathname"))
    def show_batch_card(pathname: str | None) -> bool:
        return pathname != "/group" or not api.can_write()  # a read-only dashboard has no batch jobs

    @app.callback(Output("schema", "data"), Input("url", "pathname"))
    def load_schema(pathname: str | None):  # noqa: ANN202
        if pathname != "/group":
            return no_update
        try:
            return api.schema()
        except ApiError:
            return None

    @app.callback(
        {
            "filter_columns": [Output(f"g-f{i}-col", "options") for i in range(group.FILTER_ROWS)],
            "sort": Output("g-sort", "options"),
            "columns": (Output("g-columns", "options"), Output("g-columns", "value")),
            "x": (Output("g-x", "options"), Output("g-x", "value")),
            "y": (Output("g-y", "options"), Output("g-y", "value")),
            "colour": (Output("g-colour", "options"), Output("g-colour", "value")),
            "hist": (Output("g-hcol", "options"), Output("g-hcol", "value")),
            "group": Output("g-group", "options"),
        },
        Input("schema", "data"),
        State("g-columns", "value"),
        State("g-x", "value"),
        State("g-y", "value"),
        State("g-hcol", "value"),
        State("g-colour", "value"),
    )
    def fill_controls(schema: list[dict] | None, columns, x, y, hist, colour):  # noqa: ANN001, ANN202
        if not schema:
            return no_update
        names, numbers = group.menu_columns(schema)
        try:
            groups = sorted({g for g in api.points({"columns": "moving_group"})["moving_group"] if g})
        except ApiError:
            groups = []
        shown = [c for c in (columns or group.DEFAULT_COLUMNS) if c in names]
        return {
            "filter_columns": [options(numbers)] * group.FILTER_ROWS,
            "sort": options(["main_id", *names]),
            "columns": (options(names), shown),
            "x": (options(numbers), default_choice(x, PREFERRED["x"], numbers)),
            "y": (options(numbers), default_choice(y, PREFERRED["y"], numbers)),
            "colour": (
                [{"label": "(none)", "value": group.NO_COLOUR}, *options(names)],
                colour if colour in names else group.NO_COLOUR,
            ),
            "hist": (options(numbers), default_choice(hist, PREFERRED["hist_column"], numbers)),
            "group": options(groups),
        }

    @app.callback(
        Output("g-nfilters", "data"),
        Output("g-add-filter", "disabled"),
        *[Output(f"g-frow{i}", "hidden") for i in range(group.FILTER_ROWS)],
        Input("g-add-filter", "n_clicks"),
        State("g-nfilters", "data"),
    )
    def add_filter(_clicks: int, shown: int):  # noqa: ANN202
        """ "Add filter" reveals one more filter row, up to FILTER_ROWS."""
        count = min((shown or 1) + (1 if ctx.triggered_id == "g-add-filter" else 0), group.FILTER_ROWS)
        return count, count >= group.FILTER_ROWS, *[i >= count for i in range(group.FILTER_ROWS)]

    @app.callback(
        Output("g-page", "data"),
        Input("g-prev", "n_clicks"),
        Input("g-next", "n_clicks"),
        {key: Input(CONTROLS[key][0], "value") for key in TABLE_CONTROLS},
        State("g-page", "data"),
        State("g-total", "data"),
        prevent_initial_call=True,
    )
    def change_page(_prev, _next, _filters, page, total):  # noqa: ANN001, ANN202
        """Previous and Next move one page; changing any filter, sort or page size returns to the first."""
        last = max((total["total"] - 1) // total["size"], 0)
        page = min(page or 0, last)
        if ctx.triggered_id == "g-prev":
            return max(page - 1, 0)
        if ctx.triggered_id == "g-next":
            return min(page + 1, last)
        return 0

    @app.callback(
        Output("g-table", "children"),
        Output("g-status", "children"),
        Output("g-scatter", "figure"),
        Output("g-hist", "figure"),
        Output("g-total", "data"),
        control_inputs,
        Input("g-page", "data"),
        State("schema", "data"),
    )
    def render(values: dict, page: int | None, schema: list[dict] | None):  # noqa: ANN202
        if not schema:
            return no_update, "Loading…", no_update, no_update, no_update
        state = state_from(values)
        try:
            built = group.build_view(api, state, page or 0, schema)
        except ApiError as error:
            return html.Div(str(error), className="notice error"), "", no_update, no_update, no_update
        total = {"total": built.total, "size": int(state.get("size") or group.PAGE_SIZES[1])}
        return built.table, built.status, built.scatter, built.histogram, total

    @app.callback(
        Output("g-download", "data"),
        Input("g-csv", "n_clicks"),
        control_states,
        prevent_initial_call=True,
    )
    def download(_clicks: int, values: dict):  # noqa: ANN202
        state = state_from(values)
        params = group.api_params(state)
        if state.get("columns"):
            params["columns"] = ",".join(state["columns"])
        try:
            return dcc.send_string(api.csv(params), "stars.csv")
        except ApiError:
            return no_update

    @app.callback(
        Output("g-batch-names", "value"),
        Output("g-batch-message", "children", allow_duplicate=True),
        Input("g-batch-fill", "n_clicks"),
        control_states,
        prevent_initial_call=True,
    )
    def fill_batch_names(_clicks: int, values: dict):  # noqa: ANN202
        names, message = batch.names_from_filters(api, group.api_params(state_from(values)))
        notice = html.Div(message, className="notice" if names else "notice error")
        return (names or no_update), notice

    @app.callback(
        Output("g-batch-ids", "data"),
        Output("g-batch-message", "children"),
        Output("g-batch-poll", "disabled"),
        Input("g-batch-start", "n_clicks"),
        State("g-batch-action", "value"),
        State("g-batch-names", "value"),
        State("g-batch-age", "value"),
        prevent_initial_call=True,
    )
    def start_batch(_clicks: int, action: str | None, names: str | None, age: str | None):  # noqa: ANN202
        kind, text, ids = batch.start_batch(api, action, names, age)
        return (ids, html.Div(text, className=f"notice {kind}"), not ids) if ids else (
            no_update, html.Div(text, className=f"notice {kind}"), no_update,
        )  # fmt: skip

    @app.callback(
        Output("g-batch-table", "children"),
        Output("g-batch-summary", "children"),
        Output("g-batch-poll", "disabled", allow_duplicate=True),
        Input("g-batch-poll", "n_intervals"),
        Input("g-batch-ids", "data"),
        prevent_initial_call=True,
    )
    def show_batch(_ticks: int, ids: list[str] | None):  # noqa: ANN202
        """Update the job table; polling stops once every job in the batch has finished."""
        try:
            jobs = batch.batch_jobs(api, ids)
        except ApiError as error:
            return html.Div(str(error), className="notice error"), "", no_update
        return batch.job_table(jobs), batch.summary_text(jobs), all(batch.is_finished(j) for j in jobs)

    @app.callback(
        Output("url", "pathname"),
        Output("url", "search", allow_duplicate=True),
        Input("g-scatter", "clickData"),
        prevent_initial_call=True,
    )
    def open_clicked_star(click: dict | None):  # noqa: ANN202
        point = ((click or {}).get("points") or [{}])[0]
        name = point.get("customdata")
        if not name:
            return no_update, no_update
        from urllib.parse import quote

        return "/", f"?star={quote(name)}"
