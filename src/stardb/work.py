"""What each kind of job does: fetch a new star (and fit its SED), refresh its catalogs, re-fit its SED, or
ingest one catalog or paper for it.

Used by the API (jobs run in its own process) and by the worker process (`stardb.worker`), so both do
exactly the same. The network and the model grid can be replaced, so tests run offline.
"""

from collections.abc import Callable

from sqlalchemy.orm import Session

from stardb.db import find_star_by_name
from stardb.ingest.papers import get_data_from_pdf
from stardb.ingest.simbad import resolve_name
from stardb.ingest.vizier import QueryFunction
from stardb.jobs import ProgressFn, Work
from stardb.models import Star
from stardb.sed.fit import fit_star_sed
from stardb.sed.phoenix import PhoenixGrid, load_grid
from stardb.services import Resolver, default_catalogs, fetch_summary, get_or_fetch_star, refresh_star
from stardb.surveys import add_members, find_survey

GridSource = PhoenixGrid | Callable[[], PhoenixGrid] | None


def make_work(
    action: str,
    name: str,
    max_age_days: float | None = None,
    source: str | None = None,
    survey: str | None = None,
    *,
    resolver: Resolver = resolve_name,
    query: QueryFunction | None = None,
    grid: GridSource = None,
) -> Work:
    """The function a job of this action runs: `work(session, progress) -> (result line, star's main_id)`.

    `max_age_days` is for refreshes (keep catalogs fetched that recently); `grid` is the PHOENIX grid, a
    function that gives it, or None for the committed one. An ingest names its `source` ("catalog:<key>" or
    "paper:<bibcode>") and may name a `survey` to add the star to."""

    def fit_new_star(session: Session, star: Star) -> None:
        fit_star_sed(session, star, grid=grid() if callable(grid) else (grid or load_grid()))

    def fetch(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
        # a star new to the database is fitted straight away (a star already stored is left as it is)
        star = get_or_fetch_star(
            session, name, resolver=resolver, query=query, progress=progress, fit=fit_new_star
        )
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

    def ingest(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
        """Fetch the star if it is new, take what one catalog or one paper says about it, re-fit, and add it
        to the survey if one is named."""
        kind, _, reference = (source or "").partition(":")
        star = get_or_fetch_star(
            session, name, resolver=resolver, query=query, progress=progress, fit=fit_new_star
        )
        bibcode = None
        if kind == "catalog":
            catalog = next((c for c in default_catalogs() if c.key == reference), None)
            if catalog is None:
                raise ValueError(f"{reference!r} is not a verified catalog in config/catalogs.yaml")
            progress(f"querying {catalog.name}")
            refresh_star(session, name, query=query, catalogs=[catalog])
            result = f"{catalog.name}: " + (
                next((f.status for f in star.fetches if f.catalog == catalog.key), "no query")
            ).replace("_", " ")
            bibcode = catalog.bibcode
        elif kind == "paper":
            progress(f"reading {reference}")
            report = get_data_from_pdf(session, [star.main_id], reference, resolver=resolver)
            if report.status != "loaded":
                raise ValueError(
                    f"{reference} has no curated table yet (config/papers/); its text was saved"
                    + (
                        f" and mentions {star.main_id} on pages {report.pages[star.main_id]}"
                        if report.pages.get(star.main_id)
                        else ""
                    )
                    + ". Write the CSV from those pages, then ingest again."
                )
            if star.main_id in report.missing_objects or not report.stored.get(star.main_id):
                raise ValueError(f"{reference}'s table has no values for {star.main_id}")
            session.commit()
            result = f"{reference}: {report.stored[star.main_id]} values stored"
            bibcode = reference
        else:
            raise ValueError("an ingest needs a source: catalog:<key> or paper:<bibcode>")
        progress("fitting the photosphere and the disk")
        fit_new_star(session, star)
        if survey:
            chosen = find_survey(session, survey)
            if chosen is None:
                raise ValueError(f"no survey {survey!r}")
            add_members(session, chosen, [star.main_id], bibcode)
            result += f"; added to {chosen.key}"
        session.commit()
        return result, star.main_id

    return {"fetch": fetch, "refresh": refresh, "fit": fit, "ingest": ingest}[action]
