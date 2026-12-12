import pytest
from dash import dcc
from fastapi.testclient import TestClient
from test_api import InlineExecutor, add_star, nothing_found, resolver
from test_dashboard import LocalClient

from avalanchedb.api import create_app
from avalanchedb.dashboard import group
from avalanchedb.dashboard.group_page import FLAGS, default_choice, state_from
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import JobManager

POINTS = {
    "main_id": ["HD 1", "HD 2", "HD 3", "HD 4"],
    "lstar": [1.0, 10.0, 0.0, None],
    "lstar_err_lo": [0.1, 1.0, 0.0, None],
    "lstar_err_hi": [0.2, 2.0, 0.0, None],
    "distance_pc": [10.0, 20.0, 30.0, 40.0],
    "moving_group": ["field", "beta Pic", "field", None],
    "age_myr": [100.0, None, 300.0, 400.0],
}
KINDS = {"lstar": "number", "distance_pc": "number", "moving_group": "text", "age_myr": "number"}


# --- filters ---


def test_api_params_from_the_controls() -> None:
    state = {
        "q": " tau ", "group": "beta Pic", "only_disk": True, "sort": "lstar", "desc": True,
        "filters": [("distance_pc", "5", "50"), ("lstar", None, 3), (None, "1", "2"), ("age_myr", "", "")],
    }  # fmt: skip
    assert group.api_params(state) == {
        "q": "tau", "moving_group": "beta Pic", "has_disk_component": "true", "sort": "lstar", "desc": "true",
        "min_distance_pc": "5.0", "max_distance_pc": "50.0", "max_lstar": "3.0",
    }  # fmt: skip
    assert group.api_params({}) == {}


def test_a_bound_that_is_not_a_number_is_ignored() -> None:
    params = group.api_params({"filters": [("lstar", "lots", "2,000")]})
    assert params == {"max_lstar": "2000.0"}
    assert (
        group.to_int("abc", 20) == 20
        and group.to_int("5000", 20, 2, 200) == 200
        and group.to_int("1", 20, 2, 200) == 2
    )


def test_error_columns_with_and_without_a_unit() -> None:
    columns = {
        "lstar",
        "lstar_err_lo",
        "lstar_err_hi",
        "distance_pc",
        "distance_err_lo_pc",
        "distance_err_hi_pc",
    }
    assert group.error_columns("lstar", columns) == ("lstar_err_lo", "lstar_err_hi")
    assert group.error_columns("distance_pc", columns) == ("distance_err_lo_pc", "distance_err_hi_pc")
    assert group.error_columns("age_myr", columns) is None


# --- table helpers ---


def test_cells_pages_and_status() -> None:
    assert group.cell(None) == "–" and group.cell(True) == "yes" and group.cell(12345.678) == "12346"
    assert group.cell("G2V") == "G2V" and group.cell(7) == "7"
    assert (
        group.clamp_page(9, 120, 50) == 2
        and group.clamp_page(-1, 120, 50) == 0
        and group.clamp_page(3, 0, 50) == 0
    )
    assert (
        group.page_status(120, 50, 50) == "Stars 51–100 of 120"
        and group.page_status(0, 0, 0) == "No stars match."
    )


def links_in(component) -> list:  # noqa: ANN001
    """Every dcc.Link inside a Dash component tree."""
    found = [component] if isinstance(component, dcc.Link) else []
    children = getattr(component, "children", None)
    for child in children if isinstance(children, list) else [children]:
        if child is not None and not isinstance(child, str | int | float):
            found.extend(links_in(child))
    return found


def test_star_table_links_each_name_to_its_page() -> None:
    table = group.star_table([{"main_id": "* tau Cet", "lstar": 0.447}], ["lstar"])
    (link,) = links_in(table)
    assert link.href == "/?star=%2A%20tau%20Cet" and link.children == "* tau Cet"
    assert "No stars match" in group.star_table([], ["lstar"]).children


# --- figures ---


def test_scatter_plots_stars_with_both_values_and_error_bars() -> None:
    figure, plotted = group.scatter_figure(POINTS, "distance_pc", "lstar", None, KINDS)
    assert plotted == 3  # HD 4 has no luminosity
    trace = figure.data[0]
    assert list(trace.x) == [10.0, 20.0, 30.0] and list(trace.customdata) == ["HD 1", "HD 2", "HD 3"]
    assert list(trace.error_y.array) == [0.2, 2.0, 0.0] and list(trace.error_y.arrayminus) == [0.1, 1.0, 0.0]
    assert trace.error_x is None or trace.error_x.array is None  # distance has no error columns in this table


def test_log_axes_leave_out_values_that_are_not_positive() -> None:
    figure, plotted = group.scatter_figure(POINTS, "distance_pc", "lstar", None, KINDS, log_y=True)
    assert plotted == 2 and figure.layout.yaxis.type == "log" and figure.layout.xaxis.type == "linear"


def test_scatter_colours_by_a_number_or_by_a_text_value() -> None:
    by_age, _ = group.scatter_figure(POINTS, "distance_pc", "lstar", "age_myr", KINDS)
    names = {trace.name for trace in by_age.data}
    assert "no value" in names  # HD 2 has no age
    assert any(trace.marker.showscale for trace in by_age.data)
    by_group, _ = group.scatter_figure(POINTS, "distance_pc", "lstar", "moving_group", KINDS)
    assert {trace.name for trace in by_group.data} == {"field", "beta Pic"}


def test_scatter_with_nothing_to_plot_is_an_empty_figure() -> None:
    figure, plotted = group.scatter_figure({"main_id": ["HD 1"], "a": [None], "b": [1.0]}, "a", "b", None, {})
    assert plotted == 0 and len(figure.data) == 0


def test_histogram_counts_and_log_bins() -> None:
    figure = group.histogram_figure(POINTS, "distance_pc", bins=4)
    assert sum(figure.data[0].y) == 4
    logged = group.histogram_figure(POINTS, "lstar", bins=3, log=True)
    assert sum(logged.data[0].y) == 2 and logged.layout.xaxis.type == "log"  # 0 and None are left out
    assert len(group.histogram_figure({"main_id": [], "x": []}, "x").data) == 0


def test_needed_columns_include_error_columns_once() -> None:
    available = set(POINTS)
    state = {"x": "distance_pc", "y": "lstar", "colour": "age_myr", "hist_column": "lstar"}
    assert group.needed_columns(state, available) == [
        "distance_pc", "lstar", "age_myr", "lstar_err_lo", "lstar_err_hi",
    ]  # fmt: skip
    assert group.needed_columns({"x": "lstar", "y": "lstar", "colour": group.NO_COLOUR}, available)[:1] == [
        "lstar"
    ]


# --- controls ---


def test_controls_become_a_state_with_real_flags() -> None:
    values = {
        "only_disk": ["on"],
        "desc": [],
        "x": "lstar",
        "f0_col": "lstar",
        "f0_min": "1",
        "f0_max": None,
        "f2_col": None,
    }
    state = state_from(values)
    assert state["only_disk"] is True and state["desc"] is False and state["x"] == "lstar"
    assert state["filters"][0] == ("lstar", "1", None) and len(state["filters"]) == group.FILTER_ROWS
    assert all(isinstance(state[flag], bool) for flag in FLAGS)


def test_default_choice_keeps_a_valid_choice() -> None:
    names = ["a", "lstar", "b"]
    assert default_choice("b", "lstar", names) == "b"
    assert default_choice(None, "lstar", names) == "lstar"
    assert default_choice("gone", "missing", names) == "a" and default_choice(None, None, []) is None


# --- the whole view against a real API ---


@pytest.fixture
def api(tmp_path) -> LocalClient:  # noqa: ANN001
    engine = make_engine(f"sqlite:///{tmp_path / 'group.sqlite'}")
    init_db(engine)
    factory = make_session_factory(engine)
    add_star(factory, 1, "HD 1", distance_pc=10.0, lstar=1.0, moving_group="field")
    add_star(factory, 2, "HD 2", distance_pc=30.0, lstar=5.0, moving_group="beta Pic")
    add_star(factory, 3, "HD 3", distance_pc=20.0)
    app = create_app(
        factory, resolver=resolver, query=nothing_found, jobs=JobManager(factory, InlineExecutor())
    )
    return LocalClient(TestClient(app))


def test_build_view_gives_table_status_and_figures(api) -> None:  # noqa: ANN001
    state = state_from(
        {"x": "distance_pc", "y": "lstar", "colour": "moving_group", "hist_column": "distance_pc", "size": 25,
         "columns": ["distance_pc", "lstar"], "sort": "distance_pc"}
    )  # fmt: skip
    built = group.build_view(api, state, 0, api.schema())
    assert built.total == 3 and built.status == "Stars 1–3 of 3" and built.plotted == 2
    assert [trace.name for trace in built.scatter.data] == ["beta Pic", "field"]
    assert sum(built.histogram.data[0].y) == 3
    filtered = group.build_view(api, {**state, "filters": [("distance_pc", "15", None)]}, 0, api.schema())
    assert filtered.total == 2


def test_build_view_moves_to_the_last_page_when_the_table_shrinks(api) -> None:  # noqa: ANN001
    state = state_from({"size": 25, "columns": ["distance_pc"], "x": "distance_pc", "y": "lstar"})
    built = group.build_view(api, {**state, "size": 25}, 7, api.schema())
    assert built.page == 0 and built.status == "Stars 1–3 of 3"


DUST_POINTS = {
    "main_id": ["A", "B", "C"],
    "disk_size_exponent": [-3.5, -3.9, None],
    "disk_amin_um": [4.0, 2.0, None],
    "tstar": [5000.0, 6000.0, 7000.0],
    "disk_model_radius": ["resolved", "assumed", None],
}


def test_dust_model_points_are_filled_for_a_resolved_radius_and_hollow_for_an_assumed_one() -> None:
    figure, plotted = group.scatter_figure(DUST_POINTS, "tstar", "disk_amin_um", None, {})
    assert plotted == 2
    assert list(figure.data[0].marker.symbol) == ["circle", "circle-open"]
    assert [trace.name for trace in figure.data[1:]] == ["resolved radius", "assumed radius"]

    plain, _ = group.scatter_figure(DUST_POINTS, "tstar", "tstar", None, {})
    assert len(plain.data) == 1 and plain.data[0].marker.symbol is None

    histogram = group.histogram_figure(DUST_POINTS, "disk_size_exponent", bins=2)
    assert [sum(bar.y) for bar in histogram.data] == [1, 1]
    assert [bar.name for bar in histogram.data] == ["resolved radius", "assumed radius"]


def test_a_dust_model_column_brings_the_radius_source_with_it() -> None:
    available = {"disk_amin_um", "disk_model_radius", "tstar"}
    assert "disk_model_radius" in group.needed_columns({"x": "tstar", "y": "disk_amin_um"}, available)
    assert "disk_model_radius" in group.needed_columns({"hist_column": "disk_amin_um"}, available)
    assert "disk_model_radius" not in group.needed_columns({"x": "tstar", "y": "tstar"}, available)
