"""What each kind of job does: fetch a new star (and fit its SED), refresh its catalogs, re-fit its SED, or
ingest one catalog or paper for it.

Used by the API (jobs run in its own process) and by the worker process (`avalanchedb.worker`), so both do
exactly the same. The network and the model grid can be replaced, so tests run offline.
"""

from collections.abc import Callable

from sqlalchemy.orm import Session

from avalanchedb.db import find_star_by_name
from avalanchedb.ingest.papers import get_data_from_pdf
from avalanchedb.ingest.simbad import StarNotFoundError, resolve_name
from avalanchedb.ingest.vizier import QueryFunction
from avalanchedb.jobs import ProgressFn, Work
from avalanchedb.models import Star
from avalanchedb.sed.fit import fit_star_sed
from avalanchedb.sed.grids import load_grid
from avalanchedb.sed.phoenix import PhoenixGrid
from avalanchedb.services import Resolver, default_catalogs, fetch_summary, get_or_fetch_star, refresh_star
from avalanchedb.surveys import CROSS_MATCH_HINT, add_members, find_survey, record_unresolved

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
        to the survey if one is named.

        A survey is always completed: every star named in an ingest joins it, even when the source gives
        nothing but the name (not in SIMBAD, no catalog match, or no table or row in the paper). The job then
        ends with a WARNING to cross-match the star by coordinates or an alternative name; a name SIMBAD does
        not know is kept in `survey_unresolved`."""
        kind, _, reference = (source or "").partition(":")
        chosen = find_survey(session, survey) if survey else None
        if survey and chosen is None:
            raise ValueError(f"no survey {survey!r}")
        catalog = None
        if kind == "catalog":
            catalog = next((c for c in default_catalogs() if c.key == reference), None)
            if catalog is None:
                raise ValueError(f"{reference!r} is not a verified catalog in config/catalogs.yaml")
        elif kind != "paper":
            raise ValueError("an ingest needs a source: catalog:<key> or paper:<bibcode>")
        bibcode = catalog.bibcode if catalog else reference
        try:
            star = get_or_fetch_star(
                session, name, resolver=resolver, query=query, progress=progress, fit=fit_new_star
            )
        except StarNotFoundError:
            if chosen is None:
                raise
            record_unresolved(session, chosen, name, bibcode)
            session.commit()
            return (
                f"WARNING: {name} is not in SIMBAD, so only its name is kept in {chosen.key}. "
                + CROSS_MATCH_HINT,
                None,
            )
        warnings: list[str] = []
        if catalog is not None:
            progress(f"querying {catalog.name}")
            refresh_star(session, name, query=query, catalogs=[catalog])
            status = next((f.status for f in star.fetches if f.catalog == catalog.key), "no query")
            result = f"{catalog.name}: {status.replace('_', ' ')}"
            if status != "matched" and chosen is not None:  # a survey is completed whatever the catalog holds
                warnings.append(f"{catalog.name} has no match for {star.main_id}")
        else:
            progress(f"reading {reference}")
            # by the name as given: the paper may spell it as the list does, not as SIMBAD's main name
            report = get_data_from_pdf(session, [name], reference, resolver=resolver)
            problem = None
            if report.status != "loaded":
                pages = report.pages.get(name)
                problem = f"{reference} could not be read automatically: {report.problem}" + (
                    f" (its text was saved; {star.main_id} is on pages {pages})" if pages else ""
                )
            elif name in report.missing_objects or not report.stored.get(name):
                problem = f"{reference}'s table has no values for {star.main_id}"
            if problem is not None:
                if chosen is None:
                    raise ValueError(problem)
                warnings.append(problem)
                result = f"{reference}: nothing stored"
            else:
                session.commit()
                result = f"{reference}: {report.stored[name]} values stored"
                if report.machine_read:
                    result += " (machine-read, not reviewed: data/papers/)"
        progress("fitting the photosphere and the disk")
        fit_new_star(session, star)
        if chosen is not None:
            add_members(session, chosen, [star.main_id], bibcode)
            result += f"; added to {chosen.key}"
        if warnings:
            result = f"WARNING: {'; '.join(warnings)}. {CROSS_MATCH_HINT} ({result})"
        session.commit()
        return result, star.main_id

    return {"fetch": fetch, "refresh": refresh, "fit": fit, "ingest": ingest}[action]
