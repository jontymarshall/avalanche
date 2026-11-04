"""What each kind of job does: fetch a new star, refresh its catalogs, or re-fit its SED.

Used by the API (jobs run in its own process) and by the worker process (`stardb.worker`), so both do
exactly the same. The network and the model grid can be replaced, so tests run offline.
"""

from collections.abc import Callable

from sqlalchemy.orm import Session

from stardb.db import find_star_by_name
from stardb.ingest.simbad import resolve_name
from stardb.ingest.vizier import QueryFunction
from stardb.jobs import ProgressFn, Work
from stardb.sed.fit import fit_star_sed
from stardb.sed.phoenix import PhoenixGrid, load_grid
from stardb.services import Resolver, fetch_summary, get_or_fetch_star, refresh_star

GridSource = PhoenixGrid | Callable[[], PhoenixGrid] | None


def make_work(
    action: str,
    name: str,
    max_age_days: float | None = None,
    *,
    resolver: Resolver = resolve_name,
    query: QueryFunction | None = None,
    grid: GridSource = None,
) -> Work:
    """The function a job of this action runs: `work(session, progress) -> (result line, star's main_id)`.

    `max_age_days` is for refreshes (keep catalogs fetched that recently); `grid` is the PHOENIX grid, a
    function that gives it, or None for the committed one."""

    def fetch(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
        star = get_or_fetch_star(session, name, resolver=resolver, query=query, progress=progress)
        return fetch_summary(star), star.main_id

    def refresh(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
        star = refresh_star(session, name, query=query, max_age_days=max_age_days, progress=progress)
        return fetch_summary(star), star.main_id

    def fit(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
        progress("fitting the photosphere and the disk")
        star = find_star_by_name(session, name)
        if star is None:
            raise LookupError(f"{name!r} is not in the database")
        chosen = grid() if callable(grid) else (grid or load_grid())
        report = fit_star_sed(session, star, grid=chosen)
        session.commit()
        disks = ", ".join(f"{kind}: {status}" for kind, status in report.disk_status.items())
        return f"star {report.stellar_status}" + (f"; {disks}" if disks else ""), star.main_id

    return {"fetch": fetch, "refresh": refresh, "fit": fit}[action]
