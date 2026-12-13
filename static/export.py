"""Export the Avalanche database to the files a static web page reads (`static/site/data/`).

    uv run python static/export.py            # stars in the predefined surveys
    uv run python static/export.py --all      # every stored star

The database is only read. The pages' text rows, column names and SED figures come from the dashboard's own
functions, so both show the same things. Everything written here is public once the site is published.
"""

import argparse
import json
import math
import os
import shutil
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

# one thread per process: the processes already use every core
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("NUMBA_NUM_THREADS", "1")

import plotly
from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.dashboard import group, view
from avalanchedb.dashboard.figures import FIT_COLOURS, sed_figure
from avalanchedb.dashboard.labels import DISPLAY_EXPONENTS, split_column
from avalanchedb.db import database_url, make_engine
from avalanchedb.models import Alias, Star
from avalanchedb.names import _TWO_WORDS, CONSTELLATIONS, GREEK, name_key
from avalanchedb.sed.curves import sed_curves
from avalanchedb.sed.grids import load_grid
from avalanchedb.services import star_detail, star_points, table_schema
from avalanchedb.surveys import find_survey, list_surveys, survey_star_ids

SITE = Path(__file__).parent / "site"
DATA = SITE / "data"


def read_only_session() -> Session:
    engine = make_engine(database_url())
    if engine.dialect.name == "postgresql":
        engine = engine.execution_options(postgresql_readonly=True)
    return Session(engine)


def clean(value: object) -> object:
    """JSON-ready: numbers kept to 6 significant digits, NaN and infinity as null."""
    if isinstance(value, float):
        return float(f"{value:.6g}") if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [clean(item) for item in value]
    if hasattr(value, "item"):  # a numpy number
        return clean(value.item())
    return value


def write(path: Path, content: object) -> None:
    text = json.dumps(clean(content), separators=(",", ":"), allow_nan=False, default=str)
    path.write_text(text, encoding="utf-8")


def figure_of(curves: dict | None) -> dict:
    """The dashboard's SED figure. The wavelength grid, repeated by every model curve, is stored once."""
    figure = json.loads(sed_figure(curves).to_json())
    figure["layout"].pop("template", None)
    wave = curves["wave_um"] if curves else []
    for trace in figure["data"]:
        if curves and len(trace.get("x", [])) == len(wave) and trace.get("mode") == "lines":
            trace["x"] = "wave"
            trace["y"] = [None if v is None else float(f"{v:.4g}") for v in trace["y"]]
        for kind in FIT_COLOURS:  # one legend click hides a fit's curves together
            label = "Modified blackbody" if kind == "free" else view.FIT_LABELS[kind]
            if trace.get("name", "").startswith(label):
                trace["legendgroup"] = kind
    figure["wave"] = wave
    return figure


def star_files(session: Session, star_id: int, grid: object) -> None:
    """The two files of one star: what its page shows, and the full record for downloading."""
    star = session.get(Star, star_id)
    detail = star_detail(session, star)
    curves = sed_curves(session, star, grid)
    points = curves["points"] if curves else view.points_from_photometry(detail["photometry"])
    page = {
        "name": detail["star"]["main_id"],
        "summary": view.summary_rows(detail),
        "disk": view.disk_rows(detail),
        "fitted": bool(detail["sed_fits"]),
        "blackbody": view.blackbody_rows(detail),
        "dust": view.fit_rows(detail),
        "observations": view.observation_rows(detail),
        "photometry": view.photometry_rows(points),
        "catalogs": view.catalog_rows(detail),
        "figure": figure_of(curves),
    }
    write(DATA / "stars" / f"{star_id}.json", page)
    record = {key: value for key, value in detail.items() if key != "aliases"}
    write(DATA / "records" / f"{star_id}.json", {"record": record, "sed_curves": curves})


_worker: dict = {}


def start_worker() -> None:
    _worker["session"] = read_only_session()
    _worker["grid"] = load_grid()


def export_star(star_id: int) -> tuple[int, str | None]:
    session = _worker["session"]
    try:
        star_files(session, star_id, _worker["grid"])
        return star_id, None
    except Exception as error:  # noqa: BLE001 - one bad star must not stop the export
        session.rollback()
        return star_id, f"{type(error).__name__}: {error}"
    finally:
        session.expunge_all()


def table_file(session: Session, ids: set[int]) -> None:
    """The sample page's table: one list per column, with each column's label, kind and menu membership."""
    schema = table_schema(session)
    anything, numbers = group.menu_columns(schema)
    names = {c["name"] for c in schema}
    errors = [c for name in numbers for c in (group.error_columns(name, names) or ())]
    wanted = [c for c in dict.fromkeys([*anything, *errors, group.DUST_MODEL_SOURCE]) if c in names]
    points = star_points(session, wanted)
    keep = [i for i, star_id in enumerate(points["star_id"]) if star_id in ids]
    columns = {}
    for item in schema:
        name = item["name"]
        label, unit = split_column(name)
        columns[name] = {
            "label": label,
            "unit": unit,
            "kind": item["kind"],
            "menu": name in anything,
            "exponent": DISPLAY_EXPONENTS.get(name),
            "errors": group.error_columns(name, names),
        }
    write(
        DATA / "table.json",
        {
            "columns": {name: columns[name] for name in points if name in columns},
            "data": {name: [values[i] for i in keep] for name, values in points.items()},
            "defaults": group.DEFAULT_COLUMNS,
        },
    )


def index_file(session: Session, ids: set[int], everything: bool) -> None:
    """The surveys and their stars, and every name each exported star is known by."""
    surveys = []
    for row in list_surveys(session):
        members = survey_star_ids(session, find_survey(session, row["key"])) & ids
        row.pop("unresolved")
        surveys.append({**row, "stars": len(members), "ids": sorted(members)})
    exact, keys = {}, {}
    mains = dict(session.execute(select(Star.id, Star.main_id)).all())
    for star_id, name in session.execute(select(Alias.star_id, Alias.name)):
        if star_id in ids:
            exact[name.lower()] = star_id
            keys.setdefault(name_key(name), star_id)
    for star_id in ids:
        exact[mains[star_id].lower()] = star_id
        keys.setdefault(name_key(mains[star_id]), star_id)
    write(
        DATA / "index.json",
        {
            "exported": date.today().isoformat(),
            "everything": everything,
            "surveys": surveys,
            "names": {star_id: mains[star_id] for star_id in ids},
            "exact": exact,
            "keys": keys,
            "greek": GREEK,
            "constellations": CONSTELLATIONS,
            "two_words": [[pattern.pattern, short] for pattern, short in _TWO_WORDS],
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", action="store_true", help="every stored star, not only those in surveys")
    parser.add_argument("--jobs", type=int, default=max((os.cpu_count() or 2) // 2, 1))
    args = parser.parse_args()

    with read_only_session() as session:
        if args.all:
            ids = set(session.scalars(select(Star.id)))
        else:
            ids = set()
            for row in list_surveys(session):
                ids |= survey_star_ids(session, find_survey(session, row["key"]))
        print(f"{len(ids)} stars", flush=True)
        # the old export goes only now that the database has answered
        shutil.rmtree(DATA, ignore_errors=True)  # only files this script made
        (DATA / "stars").mkdir(parents=True)
        (DATA / "records").mkdir()
        (SITE / "vendor").mkdir(exist_ok=True)
        plotly_js = Path(plotly.__file__).parent / "package_data" / "plotly.min.js"
        shutil.copy(plotly_js, SITE / "vendor" / "plotly.min.js")
        table_file(session, ids)
        index_file(session, ids, args.all)

    failed = []
    with ProcessPoolExecutor(max_workers=args.jobs, initializer=start_worker) as pool:
        for done, (star_id, error) in enumerate(pool.map(export_star, sorted(ids), chunksize=4), 1):
            if error:
                failed.append((star_id, error))
            if done % 100 == 0 or done == len(ids):
                print(f"{done} of {len(ids)} stars written, {len(failed)} failed", flush=True)
    for star_id, error in failed[:20]:
        print(f"star {star_id}: {error[:300]}")
    size = sum(f.stat().st_size for f in SITE.rglob("*") if f.is_file())
    print(f"site is {size / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
