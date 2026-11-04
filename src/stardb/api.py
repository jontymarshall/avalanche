"""FastAPI backend: look stars up, filter the group table, and run slow work as background jobs.

    GET  /health                service status and number of stored stars
    GET  /star/{name}           everything stored for one star (any known name); 404 if it is not stored
    GET  /sed/{name}            photometry points and fitted SED curves of a stored star, for plotting
    GET  /stars                 the group table: filter, sort and page (see `stars` below)
    GET  /stars/points          all matching stars, one list of values per column (for plots)
    GET  /stars.csv             all matching stars as a CSV file
    GET  /stars/columns         the column names that filters and sorting accept
    GET  /stars/schema          the same columns with their kind and origin
    POST /jobs/batch            {"action": ..., "names": [...]} -> one job per star, run a few at a time
    POST /jobs                  {"action": "fetch" | "refresh" | "fit", "name": "HD 10647"} -> 202 + job
                                (both POSTs need `Authorization: Bearer <token>` once tokens are set)
    GET  /jobs/{id}, GET /jobs  job state: queued, running, done or failed

Run locally with `uv run uvicorn stardb.api:create_default_app --factory`. Network access and the SED model
grid are injected into `create_app`, so the tests run offline. Reads are open; only starting jobs needs a
token, and no GET ever starts one.
"""

import logging
from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stardb.auth import tokens_from_environment, who_is
from stardb.db import (
    database_url,
    find_star_by_name,
    init_db,
    make_engine,
    make_session_factory,
    wide_table,
)
from stardb.ingest.simbad import resolve_name
from stardb.ingest.vizier import QueryFunction
from stardb.jobs import JobManager, ProgressFn, Work, jobs_session_factory
from stardb.models import Star, normalize_name
from stardb.sed.curves import sed_curves
from stardb.sed.fit import fit_star_sed
from stardb.sed.phoenix import PhoenixGrid, load_grid
from stardb.services import (
    MAX_PAGE_SIZE,
    Resolver,
    UnknownColumnError,
    cache_days,
    fetch_summary,
    get_or_fetch_star,
    query_stars,
    refresh_star,
    star_detail,
    star_points,
    stars_csv,
    table_schema,
)

logger = logging.getLogger(__name__)

RESERVED_QUERY_KEYS = {"sort", "desc", "limit", "offset", "q", "columns"}


MAX_BATCH = 500
MAX_NAME_LENGTH = 100  # SIMBAD identifiers are much shorter


class JobRequest(BaseModel):
    action: Literal["fetch", "refresh", "fit"]
    name: str
    # refresh only: keep catalogs fetched within this many days that did not fail (default: query them all)
    max_age_days: float | None = Field(default=None, ge=0)


class BatchRequest(BaseModel):
    action: Literal["fetch", "refresh", "fit"]
    names: list[str]
    max_age_days: float | None = Field(default=None, ge=0)  # as for JobRequest; None here means cache_days()


def clean_name(name: str) -> str:
    """A star name with its spacing tidied. Raises 422 if it is empty, too long or has control characters."""
    name = name.strip()
    if not name:
        raise HTTPException(422, "name is empty")
    if len(name) > MAX_NAME_LENGTH or not name.isprintable():
        raise HTTPException(422, f"not a star name (at most {MAX_NAME_LENGTH} printable characters)")
    return name


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError as error:
        raise HTTPException(422, f"{text!r} is not a number") from error


def _value(text: str) -> object:
    """A filter value as a flag, a number or text."""
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    try:
        return float(text)
    except ValueError:
        return text


def _filters(request: Request, q: str | None, sort: str | None, desc: bool) -> dict[str, object]:
    """The group-table filters in a request's query string, as keyword arguments for `filtered_stars`.

    `min_<column>` and `max_<column>` bound a number, `has_<column>=true` keeps stars with a value in the
    column, and any other `<column>=value` matches exactly.
    """
    minimum, maximum, equals, present = {}, {}, {}, []
    for key, text in request.query_params.items():
        if key in RESERVED_QUERY_KEYS:
            continue
        if key.startswith("min_"):
            minimum[key.removeprefix("min_")] = _number(text)
        elif key.startswith("max_"):
            maximum[key.removeprefix("max_")] = _number(text)
        elif key.startswith("has_"):
            if _value(text) is True:
                present.append(key.removeprefix("has_"))
        else:
            equals[key] = _value(text)
    return {
        "minimum": minimum, "maximum": maximum, "equals": equals, "present": present,
        "name_contains": q, "sort": sort, "descending": desc,
    }  # fmt: skip


def _column_list(columns: str | None) -> list[str] | None:
    return [c.strip() for c in columns.split(",") if c.strip()] if columns else None


def create_app(
    session_factory: sessionmaker[Session],
    *,
    resolver: Resolver = resolve_name,
    query: QueryFunction | None = None,
    grid: PhoenixGrid | Callable[[], PhoenixGrid] | None = None,
    jobs: JobManager | None = None,
    tokens: dict[str, str] | None = None,
) -> FastAPI:
    """Build the API around a session factory. `resolver`, `query` and `grid` replace the network and the
    PHOENIX grid in tests; `jobs` lets a test run jobs on its own executor. `tokens` ({SHA-256 of a token:
    its owner's name}, see `stardb.auth`) says who may start jobs; None leaves the job endpoints open."""
    app = FastAPI(title="stardb", description="Stars and their circumstellar disks.")
    manager = jobs or JobManager(session_factory)

    def require_writer(request: Request) -> str:
        """The name of whoever sent a valid bearer token ('anonymous' when no tokens are set up)."""
        if tokens is None:
            return "anonymous"
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        name = who_is(token.strip() if scheme.lower() == "bearer" else None, tokens)
        if name is None:
            raise HTTPException(
                401, "a valid API token is required to start jobs", headers={"WWW-Authenticate": "Bearer"}
            )
        return name

    Writer = Annotated[str, Depends(require_writer)]  # noqa: N806

    def stored_star(session: Session, name: str) -> Star:
        star = find_star_by_name(session, name)
        if star is None:
            raise HTTPException(
                404, f"{name!r} is not in the database; POST /jobs with action 'fetch' to add it"
            )
        return star

    def work_for(action: str, name: str, max_age_days: float | None = None) -> Work:
        def fetch(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
            star = get_or_fetch_star(session, name, resolver=resolver, query=query, progress=progress)
            return fetch_summary(star), star.main_id

        def refresh(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
            star = refresh_star(session, name, query=query, max_age_days=max_age_days, progress=progress)
            return fetch_summary(star), star.main_id

        def fit(session: Session, progress: ProgressFn) -> tuple[str, str | None]:
            progress("fitting the photosphere and the disk")
            star = stored_star(session, name)
            chosen = grid() if callable(grid) else (grid or load_grid())
            report = fit_star_sed(session, star, grid=chosen)
            session.commit()
            disks = ", ".join(f"{kind}: {status}" for kind, status in report.disk_status.items())
            return f"star {report.stellar_status}" + (f"; {disks}" if disks else ""), star.main_id

        return {"fetch": fetch, "refresh": refresh, "fit": fit}[action]

    @app.get("/health")
    def health() -> dict[str, object]:
        with session_factory() as session:
            return {
                "status": "ok",
                "stars": session.scalar(select(func.count()).select_from(Star)),
                "writes": "open" if tokens is None else "token",  # who may start jobs
            }

    @app.get("/star/{name:path}")
    def star(name: str) -> JSONResponse:
        with session_factory() as session:
            found = find_star_by_name(session, name)
            if found is None:
                raise HTTPException(404, f"{name!r} is not in the database; POST /jobs with action 'fetch'")
            return JSONResponse(_json(star_detail(session, found)))

    @app.get("/sed/{name:path}")
    def sed(name: str) -> JSONResponse:
        with session_factory() as session:
            found = stored_star(session, name)
            chosen = grid() if callable(grid) else (grid or load_grid())
            curves = sed_curves(session, found, chosen)
        if curves is None:
            raise HTTPException(404, f"{name!r} has no stellar fit yet; POST /jobs with action 'fit'")
        return JSONResponse(_json(curves))

    @app.get("/stars/columns")
    def columns() -> list[str]:
        with session_factory() as session:
            return ["star_id", *wide_table(session).reset_index().columns.drop("star_id")]

    @app.get("/stars/schema")
    def schema() -> list[dict[str, str]]:
        """Every column with its kind (number, flag or text) and origin (star, disk or measurement)."""
        with session_factory() as session:
            return table_schema(session)

    def bad_column(error: UnknownColumnError) -> HTTPException:
        return HTTPException(422, f"unknown column {error}; see GET /stars/columns")

    @app.get("/stars")
    def stars(
        request: Request,
        q: Annotated[str | None, Query(description="part of a name, matched against every alias")] = None,
        sort: str | None = None,
        desc: bool = False,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        columns: Annotated[str | None, Query(description="comma-separated columns to return")] = None,
    ) -> JSONResponse:
        """Filter the group table. Besides the parameters above, any column name filters it: `min_<column>=5`
        and `max_<column>=9` bound a number, `has_<column>=true` needs a value, `<column>=value` matches
        exactly (`moving_group=field`). A star with no value in a bounded column is left out."""
        with session_factory() as session:
            try:
                total, rows = query_stars(
                    session, columns=_column_list(columns), limit=limit, offset=offset,
                    **_filters(request, q, sort, desc),
                )  # fmt: skip
            except UnknownColumnError as error:
                raise bad_column(error) from error
        return JSONResponse(_json({"total": total, "offset": offset, "limit": limit, "stars": rows}))

    @app.get("/stars/points")
    def points(
        request: Request,
        columns: Annotated[str, Query(description="comma-separated columns to return")],
        q: str | None = None,
        sort: str | None = None,
        desc: bool = False,
    ) -> JSONResponse:
        """Every matching star as one list of values per column (same filters as /stars, no paging)."""
        with session_factory() as session:
            try:
                data = star_points(session, _column_list(columns) or [], **_filters(request, q, sort, desc))
            except UnknownColumnError as error:
                raise bad_column(error) from error
        return JSONResponse(_json(data))

    @app.get("/stars.csv")
    def stars_as_csv(
        request: Request,
        q: str | None = None,
        sort: str | None = None,
        desc: bool = False,
        columns: str | None = None,
    ) -> Response:
        """Every matching star as a CSV file (same filters as /stars, no paging)."""
        with session_factory() as session:
            try:
                text = stars_csv(session, _column_list(columns), **_filters(request, q, sort, desc))
            except UnknownColumnError as error:
                raise bad_column(error) from error
        return Response(
            text, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="stars.csv"'}
        )

    @app.post("/jobs", status_code=202)
    def start_job(request: JobRequest, writer: Writer) -> dict[str, str | None]:
        name = clean_name(request.name)
        if request.action in ("refresh", "fit"):
            with session_factory() as session:
                stored_star(session, name)
        logger.info("%s started %s of %r", writer, request.action, name)
        work = work_for(request.action, name, request.max_age_days)
        return manager.submit(request.action, name, work, writer).as_dict()

    @app.post("/jobs/batch", status_code=202)
    def start_batch(request: BatchRequest, writer: Writer) -> dict[str, object]:
        """Queue one job per name; they run a few at a time and the services' rate limits apply.

        `fetch` queues every name. `refresh` and `fit` queue the stored stars and list the others under
        `skipped`. A batch refresh keeps catalogs fetched recently (`max_age_days`, default `cache_days()`).
        """
        distinct = {
            normalize_name(n): clean_name(n) for n in reversed(request.names) if n.strip()
        }  # spacing, case
        names = list(reversed(distinct.values()))  # in the order given, the first spelling of each
        if not names:
            raise HTTPException(422, "no names given")
        if len(names) > MAX_BATCH:
            raise HTTPException(422, f"at most {MAX_BATCH} names in one batch")
        max_age = request.max_age_days if request.max_age_days is not None else cache_days()
        logger.info("%s started a batch of %s for %d stars", writer, request.action, len(names))
        queued, skipped = [], []
        with session_factory() as session:
            known = {n: find_star_by_name(session, n) is not None for n in names}
        for name in names:
            if request.action in ("refresh", "fit") and not known[name]:
                skipped.append(name)
                continue
            queued.append(
                manager.submit(
                    request.action, name, work_for(request.action, name, max_age), writer
                ).as_dict()
            )
        return {"jobs": queued, "skipped": skipped}

    @app.get("/jobs/{job_id}")
    def job(job_id: str) -> dict[str, str | None]:
        found = manager.get(job_id)
        if found is None:
            raise HTTPException(404, f"no job {job_id!r}")
        return found.as_dict()

    @app.get("/jobs")
    def recent_jobs(limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[dict[str, str | None]]:
        return [j.as_dict() for j in manager.recent(limit)]

    app.state.jobs = manager
    return app


def _json(data: object) -> object:
    """Replace NaN and infinity (not valid JSON) by None, recursively."""
    if isinstance(data, float) and data != data or data in (float("inf"), float("-inf")):
        return None
    if isinstance(data, dict):
        return {key: _json(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_json(value) for value in data]
    return data


def create_default_app() -> FastAPI:
    """The app on the project's SQLite file (created if missing), for `uvicorn --factory`.

    DATABASE_URL (PostgreSQL, migrated first: `stardb.migrate`) or STARDB_DB (another SQLite file) picks the
    database, and STARDB_API_TOKENS (see `stardb.auth`) requires a token for starting jobs. With
    DATABASE_URL_READONLY too, requests read through that (a role that cannot write) and only the jobs write.
    """
    engine = make_engine(database_url())
    init_db(engine)
    factory = make_session_factory(engine)
    read_url = database_url("DATABASE_URL_READONLY")
    read_factory = make_session_factory(make_engine(read_url)) if read_url else factory
    manager = JobManager(factory, jobs_factory=jobs_session_factory(engine, factory))
    interrupted = manager.recover_interrupted()  # this process owns the jobs: none can still be running
    if interrupted:
        logger.warning("marked %d job(s) left over from the last run as failed", interrupted)
    return create_app(read_factory, jobs=manager, tokens=tokens_from_environment() or None)
