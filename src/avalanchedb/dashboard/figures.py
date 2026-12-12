"""The SED figure of the single-star page, from the API's curves record
(`avalanchedb.sed.curves.sed_curves`)."""

import numpy as np
import plotly.graph_objects as go

from avalanchedb.dashboard.view import FIT_LABELS
from avalanchedb.sed.colour import load_tables

# Mid-tone colours that read on both a light and a dark page
FIT_COLOURS = {"free": "#e8590c", "assumed_radius": "#1c7ed6", "resolved_radius": "#2f9e44"}
STAR_COLOUR = "#868e96"
CATALOG_COLOUR = "#868e96"
PAPER_COLOUR = "#9775fa"
GRID_COLOUR = "rgba(134,142,150,0.25)"
MISSING_ERROR_FRACTION = 0.20  # a flux with no error is drawn with a 20% bar, as the fit treats it
MOVED_BY_CORRECTION = (
    0.02  # catalog values are shown beside the corrected ones when a correction moves them 2%
)


def _error_bars(points: list[dict]) -> list[float]:
    return [
        p["error_jy"] if p["error_jy"] is not None else MISSING_ERROR_FRACTION * p["corrected_jy"]
        for p in points
    ]


def _hover(point: dict) -> str:
    text = f"{point['band']} ({point['catalog']})"
    if abs(point["correction"] - 1) >= 5e-4:
        text += f"<br>colour correction: divided by {point['correction']:.3f}"
    return text


def sed_figure(curves: dict | None, shown: tuple[str, ...] = tuple(FIT_COLOURS)) -> go.Figure:
    """Flux density (Jy) against wavelength (micron): photometry, the star and the chosen disk fits.

    Fits are drawn as cold component (solid) and warm component (dotted); the free fit also gets the total
    (dashed). Points the fit did not use are crosses; catalog fluxes that a colour correction moved are
    repeated as open circles at their catalog value. An empty figure is returned for None.
    """
    figure = go.Figure()
    figure.update_layout(
        template="none",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin={"l": 64, "r": 16, "t": 8, "b": 64},
        legend={"orientation": "h", "y": -0.28, "font": {"size": 11}},
        hovermode="closest",
    )
    axis = {"type": "log", "gridcolor": GRID_COLOUR, "zeroline": False, "linecolor": STAR_COLOUR}
    figure.update_xaxes(
        title={"text": "Wavelength (µm)", "standoff": 10}, range=[np.log10(0.3), np.log10(3000)], **axis
    )
    figure.update_yaxes(title="Flux density (Jy)", **axis)
    if curves is None:
        return figure

    wave = curves["wave_um"]
    star_label = f"Star ({curves['model_grid'].upper()})"
    figure.add_scatter(x=wave, y=curves["star_jy"], mode="lines", name=star_label,
                       line={"color": STAR_COLOUR, "width": 1.5}, hoverinfo="skip")  # fmt: skip
    for kind in (k for k in FIT_COLOURS if k in shown and k in curves["fits"]):
        fit, colour, label = curves["fits"][kind], FIT_COLOURS[kind], FIT_LABELS[kind]
        if fit["cold"] is not None:
            figure.add_scatter(x=wave, y=[v if v > 0 else None for v in fit["cold"]], mode="lines",
                               name=label, line={"color": colour, "width": 2}, hoverinfo="skip")  # fmt: skip
        if fit["warm"] is not None:
            figure.add_scatter(x=wave, y=[v if v > 0 else None for v in fit["warm"]], mode="lines",
                               name=f"{label}, second component",
                               line={"color": colour, "width": 1.5, "dash": "dot"},
                               hoverinfo="skip")  # fmt: skip
        if kind == "free":
            figure.add_scatter(x=wave, y=fit["total_jy"], mode="lines", name="Modified blackbody total",
                               line={"color": colour, "width": 1.5, "dash": "dash"},
                               hoverinfo="skip")  # fmt: skip

    rules = load_tables().sources
    groups = {
        "Catalog photometry": [p for p in curves["points"] if p["used"] and not rules.is_paper(p["catalog"])],
        "Paper photometry": [p for p in curves["points"] if p["used"] and rules.is_paper(p["catalog"])],
    }
    for name, points in groups.items():
        for limit in (False, True):
            chosen = [p for p in points if p["is_upper_limit"] == limit]
            if not chosen:
                continue
            colour = PAPER_COLOUR if name.startswith("Paper") else CATALOG_COLOUR
            figure.add_scatter(
                x=[p["wavelength_um"] for p in chosen], y=[p["corrected_jy"] for p in chosen], mode="markers",
                name=name + (" (limits)" if limit else ""), showlegend=not limit,
                text=[_hover(p) for p in chosen],
                marker={"color": colour, "size": 8, "symbol": "triangle-down" if limit else
                        ("diamond" if name.startswith("Paper") else "circle")},
                error_y=None if limit else {"type": "data", "array": _error_bars(chosen), "color": colour,
                                            "thickness": 1, "width": 2},
                hovertemplate="%{text}<br>%{x:.4~r} µm  %{y:.4~r} Jy<extra></extra>",
            )  # fmt: skip
    unused = [p for p in curves["points"] if not p["used"]]
    if unused:
        figure.add_scatter(
            x=[p["wavelength_um"] for p in unused], y=[p["flux_jy"] for p in unused], mode="markers",
            name="Not used in the fit", text=[f"{p['band']} ({p['catalog']})" for p in unused],
            marker={"color": STAR_COLOUR, "size": 7, "symbol": "x"},
            hovertemplate="%{text}<br>%{x:.4~r} µm  %{y:.4~r} Jy<extra></extra>",
        )  # fmt: skip
    moved = [p for p in curves["points"] if p["used"] and abs(p["correction"] - 1) > MOVED_BY_CORRECTION]
    if moved:
        figure.add_scatter(
            x=[p["wavelength_um"] for p in moved], y=[p["flux_jy"] for p in moved], mode="markers",
            name="Catalog value before colour correction",
            text=[f"{p['band']}: corrected by 1/{p['correction']:.3f}" for p in moved],
            marker={"color": "rgba(0,0,0,0)", "size": 9, "symbol": "circle-open",
                    "line": {"color": STAR_COLOUR, "width": 1.2}},
            hovertemplate="%{text}<br>%{x:.4~r} µm  %{y:.4~r} Jy<extra></extra>",
        )  # fmt: skip

    fluxes = [p["corrected_jy"] for p in curves["points"] if p["used"]] or [1e-3]
    figure.update_yaxes(
        range=[np.log10(min(fluxes)) - 0.7, np.log10(max(max(fluxes), max(curves["star_jy"]))) + 0.5]
    )
    return figure
