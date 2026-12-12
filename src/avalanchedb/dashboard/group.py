"""The group view's logic: API filters from the controls, the star table, the scatter plot and the histogram.

Everything here is plain data in and out (no Dash callbacks), so it is tested directly. The controls arrive as
one dict (`state`), with the keys listed in `STATE_KEYS`.
"""

import re
from dataclasses import dataclass
from urllib.parse import quote

import numpy as np
import plotly.graph_objects as go
from dash import dcc, html

from avalanchedb.dashboard.labels import (
    DISPLAY_EXPONENTS,
    axis_title,
    exponent_for,
    header,
    split_column,
)
from avalanchedb.dashboard.view import DASH, number

FILTER_ROWS = 6  # the page shows one and adds the rest on request
PAGE_SIZES = [25, 50, 100, 250]
DEFAULT_COLUMNS = [
    "spectral_type",
    "distance_pc",
    "tstar",
    "lstar",
    "mstar",
    "age_myr",
    "moving_group",
    "disk_fractional_luminosity",
    "disk_dust_temperature_k",
    "disk_dust_mass_mearth",
    "survey_aliases",
    "survey_bibcodes",
]
NO_COLOUR = "(none)"
STATE_KEYS = [
    "survey", "names", "guest", "q", "group", "only_disk", "filters", "sort", "desc", "size", "columns",
    "x", "y", "colour", "log_x", "log_y", "hist_column", "bins", "log_hist",
]  # fmt: skip
PALETTE = ["#e8590c", "#1c7ed6", "#2f9e44", "#9775fa", "#f08c00", "#0c8599", "#d6336c", "#868e96"]
GRID_COLOUR = "rgba(134,142,150,0.25)"
AXIS_COLOUR = "#868e96"
# Columns of the dust model: drawn filled where it used a resolved radius, hollow where an assumed one
DUST_MODEL_COLUMNS = {"disk_size_exponent", "disk_amin_um"}
DUST_MODEL_SOURCE = "disk_model_radius"


# --- which columns the menus offer ---


def is_error_column(name: str) -> bool:
    """Error columns are drawn as error bars and never offered in a menu: `lstar_err_lo`, `distance_err_hi_pc`
    and the Gaia FLAME interval ends `mass_flame_lower`, `age_flame_upper`."""
    return "_err_" in name or name.endswith(("_lower", "_upper"))


# Raw catalog values that the table also holds as an adopted or fitted column (shown there instead):
# proper motion (`pm_ra_masyr`), age (`age_myr`), mass (`mstar`), temperature (`tstar`) and log g (`logg`,
# from the PHOENIX fit; the Gaia value `logg_gspphot` only starts that fit).
DUPLICATE_COLUMNS = {"pm_ra", "pm_dec", "age", "age_flame", "mass_flame", "teff_gspphot", "logg_gspphot"}
# Photometry is not offered: only physical or model-derived parameters. (The Stromgren indices are stored as
# measurements, so they reach the table.)
PHOTOMETRY_PREFIXES = ("strom_",)


def is_hidden_column(name: str) -> bool:
    """Columns left out of every menu, so that the menus offer one physical or fitted value per quantity:
    error columns, the parallax (the distance is derived from it), every distance except the adopted
    `distance_pc`, duplicates of adopted values (`DUPLICATE_COLUMNS`) and photometry."""
    if is_error_column(name) or name.startswith("parallax") or name in DUPLICATE_COLUMNS:
        return True
    if name.startswith(PHOTOMETRY_PREFIXES):
        return True
    return name.startswith("distance") and name != "distance_pc"


def menu_columns(schema: list[dict]) -> tuple[list[str], list[str]]:
    """(columns for menus that take any column, columns for menus that take numbers) from the table schema.

    True/false flags (such as `..._is_upper_limit`) and the hidden columns are left out of both. Text columns
    stay in the first list, where they make sense (columns to show, sort, colour by), but not in the second.
    """
    shown = [c for c in schema if c["name"] not in ("star_id", "main_id") and not is_hidden_column(c["name"])]
    anything = [c["name"] for c in shown if c["kind"] != "flag"]
    numbers = [c["name"] for c in shown if c["kind"] == "number"]
    return anything, numbers


# --- filters ---


def to_float(text: object) -> float | None:
    """A number typed into a box (or a number), or None when it is empty or not a number."""
    try:
        return float(str(text).strip().replace(",", "")) if text not in (None, "") else None
    except ValueError:
        return None


def to_int(text: object, default: int, low: int = 1, high: int = 1000) -> int:
    """A whole number typed into a box, kept between `low` and `high`; `default` when it is not a number."""
    value = to_float(text)
    return default if value is None else min(max(int(value), low), high)


def api_params(state: dict) -> dict[str, str]:
    """The API's query parameters (`/stars`, `/stars/points`, `/stars.csv`) for the filter controls.

    `state["filters"]` is a list of (column, minimum, maximum) rows; rows without a column are skipped and a
    blank bound is left off. `group` is a moving group (or empty for all) and `only_disk` keeps stars
    with a disk. `survey` (a key or alias) keeps the stars of that predefined sample; the other filters then
    narrow it; `names` (text, one name per line) keeps the stored stars with those names. A guest
    (`state["guest"]`) sends only the survey and the sort, which is all the API lets a guest use.
    """
    params: dict[str, str] = {}
    if state.get("survey"):
        params["survey"] = state["survey"]
    if state.get("guest"):
        if state.get("sort"):
            params["sort"] = state["sort"]
            if state.get("desc"):
                params["desc"] = "true"
        return params
    if state.get("names") and str(state["names"]).strip():
        wanted = [n.strip() for n in re.split(r"[\n;,]+", str(state["names"])) if n.strip()]
        params["names"] = "\n".join(wanted)
    if state.get("q"):
        params["q"] = state["q"].strip()
    if state.get("group"):
        params["moving_group"] = state["group"]
    if state.get("only_disk"):
        params["has_disk_component"] = "true"
    for column, low, high in state.get("filters") or []:
        if not column:
            continue
        if (bound := to_float(low)) is not None:
            params[f"min_{column}"] = str(bound)
        if (bound := to_float(high)) is not None:
            params[f"max_{column}"] = str(bound)
    if state.get("sort"):
        params["sort"] = state["sort"]
        if state.get("desc"):
            params["desc"] = "true"
    return params


def error_columns(column: str, available: set[str] | list[str]) -> tuple[str, str] | None:
    """The (lower, upper) error columns of `column`, if the table has them.

    Errors are stored as `<name>_err_lo` / `_err_hi` or, with a unit, `<name>_err_lo_<unit>`: `lstar` has
    `lstar_err_lo`, `distance_pc` has `distance_err_lo_pc`.
    """
    names = set(available)
    candidates = [(f"{column}_err_lo", f"{column}_err_hi")]
    if "_" in column:
        base, unit = column.rsplit("_", 1)
        candidates.append((f"{base}_err_lo_{unit}", f"{base}_err_hi_{unit}"))
    return next((pair for pair in candidates if pair[0] in names and pair[1] in names), None)


# --- table ---


def cell(value: object) -> str:
    if value is None:
        return DASH
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int | float):
        return number(float(value), 4)
    return str(value)


def table_cell(column: str, value: object) -> str:
    """A table cell; columns with a fixed display unit (fractional luminosity, in 10^-6) are scaled."""
    exponent = DISPLAY_EXPONENTS.get(column, 0)
    if exponent and isinstance(value, int | float) and not isinstance(value, bool):
        value = value / 10**exponent
    return cell(value)


def star_link(name: str) -> dcc.Link:
    return dcc.Link(name, href=f"/?star={quote(name)}")


def star_table(rows: list[dict], columns: list[str]) -> html.Div:
    """The page of stars as a table; the name links to the single-star page."""
    if not rows:
        return html.P("No stars match these filters.", className="muted")
    head = html.Thead(html.Tr([html.Th("Name"), *(html.Th(header(c)) for c in columns)]))
    body = html.Tbody(
        [
            html.Tr(
                [html.Td(star_link(row["main_id"])), *(html.Td(table_cell(c, row.get(c))) for c in columns)]
            )
            for row in rows
        ]
    )
    return html.Div(html.Table([head, body]), className="scroll rows10")  # ten rows tall, then scrolls


def page_status(total: int, offset: int, shown: int) -> str:
    """ "Stars 51-100 of 230" for the current page."""
    if total == 0:
        return "No stars match."
    return f"Stars {offset + 1}–{offset + shown} of {total}"


def clamp_page(page: int, total: int, size: int) -> int:
    """The page number kept inside 0 .. last page."""
    last = max((total - 1) // size, 0)
    return min(max(page, 0), last)


# --- plots ---


def _axes(figure: go.Figure, x_title: str, y_title: str, log_x: bool, log_y: bool) -> None:
    figure.update_layout(
        template="none", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin={"l": 64, "r": 16, "t": 24, "b": 56}, hovermode="closest",
        legend={"font": {"size": 11}},
    )  # fmt: skip
    axis = {"gridcolor": GRID_COLOUR, "zeroline": False, "linecolor": AXIS_COLOUR}
    figure.update_xaxes(title=x_title, type="log" if log_x else "linear", **axis)
    figure.update_yaxes(title=y_title, type="log" if log_y else "linear", **axis)


def _clean(values: list) -> list[float | None]:
    return [None if v is None else float(v) for v in values]


def scatter_figure(
    points: dict[str, list], x: str, y: str, colour: str | None, kinds: dict[str, str],
    log_x: bool = False, log_y: bool = False,
) -> tuple[go.Figure, int]:  # fmt: skip
    """`y` against `x` for every star with both values, with error bars where the table has them.

    `colour` is None, a numeric column (a colour scale) or a text column (one colour per value). A log axis
    leaves out values that are not positive. Returns the figure and the number of stars plotted.
    """
    figure = go.Figure()
    exp_x, exp_y = exponent_for(x, points[x]), exponent_for(y, points[y])  # axes in units of 10^exponent
    xs = [None if v is None else v / 10**exp_x for v in _clean(points[x])]
    ys = [None if v is None else v / 10**exp_y for v in _clean(points[y])]
    names = points["main_id"]
    hollow = [False] * len(xs)
    marked = bool({x, y, colour} & DUST_MODEL_COLUMNS) and DUST_MODEL_SOURCE in points
    if marked:
        hollow = [source == "assumed" for source in points[DUST_MODEL_SOURCE]]
    keep = [
        i for i in range(len(xs))
        if xs[i] is not None and ys[i] is not None and (not log_x or xs[i] > 0) and (not log_y or ys[i] > 0)
    ]  # fmt: skip
    _axes(figure, axis_title(x, exp_x), axis_title(y, exp_y), log_x, log_y)
    if not keep:
        return figure, 0

    def errors(column: str, exponent: int, indices: list[int]) -> dict | None:
        pair = error_columns(column, points.keys())
        if pair is None:
            return None
        low, high = _clean(points[pair[0]]), _clean(points[pair[1]])
        return {
            "type": "data", "symmetric": False, "thickness": 1, "width": 0,
            "array": [(high[i] or 0.0) / 10**exponent for i in indices],
            "arrayminus": [(low[i] or 0.0) / 10**exponent for i in indices],
            "color": "rgba(134,142,150,0.55)",
        }  # fmt: skip

    def add(indices: list[int], name: str | None, marker: dict) -> None:
        if marked:
            marker = {**marker, "symbol": ["circle-open" if hollow[i] else "circle" for i in indices]}
        figure.add_scatter(
            x=[xs[i] for i in indices], y=[ys[i] for i in indices], mode="markers", name=name or "stars",
            showlegend=name is not None, customdata=[names[i] for i in indices],
            text=[names[i] for i in indices],
            marker={"size": 8, **marker}, error_x=errors(x, exp_x, indices),
            error_y=errors(y, exp_y, indices),
            hovertemplate="%{text}<br>" + f"{split_column(x)[0]}: %{{x:.4~r}}<br>"
            f"{split_column(y)[0]}: %{{y:.4~r}}<extra></extra>",
        )  # fmt: skip

    if colour and colour in points and kinds.get(colour) == "number":
        exp_c = exponent_for(colour, points[colour])
        values = [None if v is None else v / 10**exp_c for v in _clean(points[colour])]
        with_value = [i for i in keep if values[i] is not None]
        without = [i for i in keep if values[i] is None]
        if without:
            add(without, "no value", {"color": AXIS_COLOUR, "opacity": 0.5})
        add(with_value, None, {"color": [values[i] for i in with_value], "colorscale": "Viridis",
                               "showscale": True,
                               "colorbar": {"title": {"text": axis_title(colour, exp_c)},
                                            "thickness": 12}})  # fmt: skip
    elif colour and colour in points:
        groups: dict[str, list[int]] = {}
        for i in keep:
            groups.setdefault(cell(points[colour][i]), []).append(i)
        for position, (label, indices) in enumerate(sorted(groups.items())):
            add(indices, label, {"color": PALETTE[position % len(PALETTE)]})
    else:
        add(keep, None, {"color": PALETTE[1]})
    if marked:  # two entries without data, to say what filled and hollow mean
        for symbol, label in (("circle", "resolved radius"), ("circle-open", "assumed radius")):
            figure.add_scatter(x=[None], y=[None], mode="markers", name=label, showlegend=True,
                               marker={"size": 8, "symbol": symbol, "color": AXIS_COLOUR})  # fmt: skip
        figure.update_layout(showlegend=True, legend={"orientation": "h", "x": 1, "xanchor": "right",
                                                      "y": 1.02, "yanchor": "bottom"})  # fmt: skip
    figure.add_annotation(text=f"{len(keep)} stars", xref="paper", yref="paper", x=0, y=1.08, showarrow=False,
                          font={"size": 11, "color": AXIS_COLOUR})  # fmt: skip
    return figure, len(keep)


def histogram_figure(points: dict[str, list], column: str, bins: int = 20, log: bool = False) -> go.Figure:
    """Counts of stars per bin of `column` (log-spaced bins for a log axis, which skips values <= 0)."""
    figure = go.Figure()
    exponent = exponent_for(column, points[column])
    kept = [i for i, v in enumerate(_clean(points[column])) if v is not None and (v > 0 or not log)]
    values = np.array([points[column][i] / 10**exponent for i in kept], dtype=float)
    _axes(figure, axis_title(column, exponent), "Number of stars", log, False)
    if values.size == 0:
        return figure
    bins = max(int(bins), 1)
    if log:
        edges = np.logspace(np.log10(values.min()), np.log10(values.max() * (1 + 1e-9)), bins + 1)
    else:
        edges = np.linspace(
            values.min(), values.max() if values.max() > values.min() else values.min() + 1, bins + 1
        )
    counts, edges = np.histogram(values, bins=edges)
    centres = ((edges[:-1] + edges[1:]) / 2).tolist()
    widths = np.diff(edges).tolist()
    if column not in DUST_MODEL_COLUMNS or DUST_MODEL_SOURCE not in points:
        figure.add_bar(x=centres, y=counts.tolist(), width=widths, marker={"color": PALETTE[1]},
                       hovertemplate="%{x:.4~r}: %{y} stars<extra></extra>")  # fmt: skip
        return figure
    assumed = np.array([points[DUST_MODEL_SOURCE][i] == "assumed" for i in kept], dtype=bool)
    # stacked bars: filled for the stars with a resolved radius, outlines on top for an assumed one
    for label, chosen, fill in (
        ("resolved radius", ~assumed, PALETTE[1]),
        ("assumed radius", assumed, "rgba(0,0,0,0)"),
    ):
        figure.add_bar(x=centres, y=np.histogram(values[chosen], bins=edges)[0].tolist(), width=widths,
                       name=label, marker={"color": fill, "line": {"color": PALETTE[1], "width": 1.5}},
                       hovertemplate="%{x:.4~r}: %{y} stars<extra>" + label + "</extra>")  # fmt: skip
    figure.update_layout(barmode="stack", showlegend=True, legend={"orientation": "h", "x": 1,
                         "xanchor": "right", "y": 1.02, "yanchor": "bottom"})  # fmt: skip
    return figure


@dataclass
class GroupView:
    """What the group page shows for one set of controls."""

    table: html.Div
    status: str
    total: int
    page: int
    scatter: go.Figure
    histogram: go.Figure
    plotted: int


def needed_columns(state: dict, available: set[str]) -> list[str]:
    """The columns the plots need from /stars/points: axes, colour, histogram and their error columns."""
    chosen = [c for c in (state.get("x"), state.get("y")) if c]
    wanted = [
        *chosen,
        state.get("colour") if state.get("colour") != NO_COLOUR else None,
        state.get("hist_column"),
    ]
    for column in chosen:
        wanted.extend(error_columns(column, available) or [])
    if DUST_MODEL_COLUMNS & set(wanted) and DUST_MODEL_SOURCE in available:
        wanted.append(DUST_MODEL_SOURCE)
    return list(dict.fromkeys(c for c in wanted if c))


def build_view(api, state: dict, page: int, schema: list[dict]) -> GroupView:  # noqa: ANN001
    """Ask the API for the table page and the plot data, and build the table and both figures."""
    params = api_params(state)
    size = int(state.get("size") or PAGE_SIZES[1])
    columns = [c for c in (state.get("columns") or DEFAULT_COLUMNS)]
    first = api.stars(
        {**params, "columns": ",".join(columns), "limit": str(size), "offset": str(page * size)}
    )
    page = clamp_page(page, first["total"], size)
    if page * size != first["offset"]:  # the filters shrank the table: read the page that exists
        first = api.stars(
            {**params, "columns": ",".join(columns), "limit": str(size), "offset": str(page * size)}
        )

    available = {c["name"] for c in schema}
    kinds = {c["name"]: c["kind"] for c in schema}
    wanted = needed_columns(state, available)
    points = api.points({**params, "columns": ",".join(wanted)}) if wanted else {"main_id": []}
    x, y = state.get("x"), state.get("y")
    colour = state.get("colour") if state.get("colour") not in (None, NO_COLOUR) else None
    if x and y and x in points and y in points:
        scatter, plotted = scatter_figure(
            points, x, y, colour, kinds, bool(state.get("log_x")), bool(state.get("log_y"))
        )
    else:
        scatter, plotted = go.Figure(), 0
    column = state.get("hist_column")
    histogram = (
        histogram_figure(points, column, to_int(state.get("bins"), 20, 2, 200), bool(state.get("log_hist")))
        if column and column in points
        else go.Figure()
    )
    return GroupView(
        star_table(first["stars"], columns),
        page_status(first["total"], first["offset"], len(first["stars"])),
        first["total"], page, scatter, histogram, plotted,
    )  # fmt: skip
