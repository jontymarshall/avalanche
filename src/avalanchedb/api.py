"""FastAPI backend: look stars up, filter the group table, and run slow work as background jobs.

    GET  /health                service status and number of stored stars
    POST /auth/login            {"username", "password"} -> a session token; GET /auth/me: who the caller is
    GET  /surveys               the predefined samples; POST /surveys, POST /surveys/{key}/members and
                                GET /surveys/{key}/unresolved (admin)
    GET  /star/{name}           everything stored for one star (any known name); 404 if it is not stored
    GET  /sed/{name}            photometry points and fitted SED curves of a stored star, for plotting
    GET  /stars                 the group table: filter, sort and page (see `stars` below)
    GET  /stars/points          all matching stars, one list of values per column (for plots)
    GET  /stars.csv             all matching stars as a CSV file
    GET  /stars/columns         the column names that filters and sorting accept
    GET  /stars/schema          the same columns with their kind and origin
    POST /jobs/batch            {"action": ..., "names": [...]} -> one job per star, run a few at a time
    POST /ingest                {"kind": "catalog" | "paper", "source": ..., "names": [...], "survey": ...}
    POST /jobs                  {"action": "fetch" | "refresh" | "fit", "name": "HD 10647"} -> 202 + job
    GET  /jobs/{id}, GET /jobs  job state: queued, running, done or failed
Who may do what (`avalanchedb.auth`; send `Authorization: Bearer <token>`): a guest looks up single stars and
reads the predefined surveys (`/stars?survey=REASONS`, no other filters); a user may also filter freely, give
name lists and download CSV; an admin may also start, list and read jobs and edit surveys. With no accounts
and no API tokens everyone is an admin.

Run locally with `uv run uvicorn avalanchedb.api:create_default_app --factory`. Network access and the SED
model grid are injected into `create_app`, so the tests run offline. No GET ever starts a job.
"""

import logging
import os
import re
from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from avalanchedb.auth import (
    GUEST,
    Principal,
    accounts_exist,
    authenticate,
    make_account_session_token,
    make_secret,
    principal_for_session,
    tokens_from_environment,
    who_is,
)
from avalanchedb.db import (
    database_url,
    find_star_by_name,
    init_db,
    make_engine,
    make_session_factory,
    wide_table,
)
from avalanchedb.deployment import (
    LOOPBACK,
    LoginThrottle,
    SlidingWindow,
    is_public,
    public_problems,
    requests_per_minute,
)
from avalanchedb.ingest.papers import CURATED_DIR
from avalanchedb.ingest.simbad import resolve_name
from avalanchedb.ingest.stored_sources import bibcode_from_stem
from avalanchedb.ingest.vizier import QueryFunction
from avalanchedb.jobs import JobManager, Work, jobs_session_factory
from avalanchedb.models import Star
from avalanchedb.names import name_key
from avalanchedb.sed.curves import sed_curves
from avalanchedb.sed.grids import load_grid
from avalanchedb.sed.phoenix import PhoenixGrid
from avalanchedb.services import (
    MAX_PAGE_SIZE,
    Resolver,
    UnknownColumnError,
    UnknownSurveyError,
    cache_days,
    default_catalogs,
    query_stars,
    star_detail,
    star_points,
    stars_csv,
    table_schema,
)
from avalanchedb.surveys import (
    add_members,
    find_survey,
    list_surveys,
    seed_members,
    sync_surveys,
    unresolved_names,
    upsert_survey,
)
from avalanchedb.work import make_work

logger = logging.getLogger(__name__)

RESERVED_QUERY_KEYS = {"sort", "desc", "limit", "offset", "q", "columns", "survey", "names"}
GUEST_QUERY_KEYS = {"survey", "columns", "sort", "desc", "limit", "offset"}  # all a guest may send to /stars
MAX_BATCH = 500
MAX_NAMES_IN_QUERY = 2000
MAX_NAME_LENGTH = 100  # SIMBAD identifiers are much shorter


class JobRequest(BaseModel):
    action: Literal["fetch", "refresh", "fit"]
    name: str
    # refresh only: keep catalogs fetched within this many days that did not fail (default: query them all)
    max_age_days: float | None = Field(default=None, ge=0)


class LoginRequest(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)


class SurveyRequest(BaseModel):
    key: str = Field(max_length=100)
    alias: str | None = Field(default=None, max_length=100)
    name: str | None = None
    bibcodes: list[str] | str | None = None
    description: str | None = None
    parent: str | None = None


class MembersRequest(BaseModel):
    names: list[str]
    bibcode: str | None = Field(default=None, max_length=30)


class IngestRequest(BaseModel):
    kind: Literal["catalog", "paper"]
    source: str = Field(min_length=1, max_length=60)  # a catalog key, or a paper's bibcode
    names: list[str]
    survey: str | None = None  # a survey (key or alias) to add the stars to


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
    survey = request.query_params.get("survey") or None
    names = _name_list(request.query_params.get("names"))
    return {
        "minimum": minimum, "maximum": maximum, "equals": equals, "present": present,
        "name_contains": q, "survey": survey, "name_list": names, "sort": sort, "descending": desc,
    }  # fmt: skip


def _name_list(text: str | None) -> list[str] | None:
    """The star names in a `names` parameter (separated by newlines, semicolons or "|"), None if absent."""
    if text is None:
        return None
    return [part.strip() for part in re.split(r"[\n;|]+", text) if part.strip()][:MAX_NAMES_IN_QUERY]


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
    secret: str | None = None,
    write_factory: sessionmaker[Session] | None = None,
    public: bool = False,
) -> FastAPI:
    """Build the API around a session factory. `resolver`, `query` and `grid` replace the network and the
    PHOENIX grid in tests; `jobs` lets a test run jobs on its own executor. `tokens` ({SHA-256 of a token:
    its owner's name}, see `avalanchedb.auth`) are admin API tokens. Accounts in the `users` table sign in
    with `POST /auth/login`; their session tokens are signed with `secret`. With no tokens and no accounts the
    API is open: every caller is an admin. `write_factory` (default `session_factory`) is for the few writes
    the API makes itself (surveys); `session_factory` may be a read-only connection. With `public` (see
    `avalanchedb.deployment`) the API is never open, has no /docs pages and limits requests per address."""
    docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if public else {}
    app = FastAPI(title="avalanchedb", description="Stars and their circumstellar disks.", **docs)
    if public and (limit := requests_per_minute()):
        _limit_requests(app, limit)
    manager = jobs or JobManager(session_factory)

    signing_key = secret or make_secret()
    auth_factory = write_factory or session_factory
    throttle = LoginThrottle()

    def is_open() -> bool:
        """No tokens and no accounts: nobody has been set up to sign in, so everyone is an admin."""
        if public or tokens:
            return False
        with session_factory() as session:
            return not accounts_exist(session)

    def principal(request: Request) -> Principal:
        """Who is asking: a valid bearer token gives its owner; none gives a guest; a bad one is refused."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip() if scheme.lower() == "bearer" else ""
        if is_open():
            return Principal("anonymous", "admin")
        if not token:
            return GUEST
        if tokens and (owner := who_is(token, tokens)) is not None:
            return Principal(owner, "admin")
        with session_factory() as session:
            found = principal_for_session(session, token, signing_key)
        if found is None:
            raise HTTPException(
                401, "the session is not valid (sign in again)", headers={"WWW-Authenticate": "Bearer"}
            )
        return found

    def require(role: str) -> Callable[[Request], Principal]:
        def check(request: Request) -> Principal:
            who = principal(request)
            if not who.allows(role):
                if who.role == "guest":
                    raise HTTPException(
                        401, f"sign in as {role} to do this", headers={"WWW-Authenticate": "Bearer"}
                    )
                raise HTTPException(403, f"this needs the {role} role; you are a {who.role}")
            return who

        return check

    Anyone = Annotated[Principal, Depends(principal)]  # noqa: N806
    User = Annotated[Principal, Depends(require("user"))]  # noqa: N806
    Admin = Annotated[Principal, Depends(require("admin"))]  # noqa: N806

    def guard_sample(request: Request, who: Principal) -> None:
        """A guest may read only a predefined survey: `survey` is required and the filters are not allowed."""
        if who.allows("user"):
            return
        extra = sorted(set(request.query_params) - GUEST_QUERY_KEYS)
        if extra or not request.query_params.get("survey"):
            raise HTTPException(
                401,
                "a guest can only open a predefined survey (?survey=...); sign in to filter freely",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def stored_star(session: Session, name: str) -> Star:
        star = find_star_by_name(session, name)
        if star is None:
            raise HTTPException(
                404, f"{name!r} is not in the database; POST /jobs with action 'fetch' to add it"
            )
        return star

    def work_for(
        action: str,
        name: str,
        max_age_days: float | None = None,
        source: str | None = None,
        survey: str | None = None,
    ) -> Work:
        return make_work(
            action, name, max_age_days, source, survey, resolver=resolver, query=query, grid=grid
        )

    @app.get("/health")
    def health() -> dict[str, object]:
        with session_factory() as session:
            stars = session.scalar(select(func.count()).select_from(Star))
        waiting, oldest = manager.queue_state()
        return {
            "status": "ok",
            "stars": stars,
            "writes": "open" if is_open() else "login",  # open: everyone is an admin
            "queued_jobs": waiting,
            "oldest_queued_seconds": None
            if oldest is None
            else round(oldest),  # growing: no worker is running
        }

    @app.post("/auth/login")
    def login(request: LoginRequest, http: Request) -> dict[str, object]:
        """Check a user name and password; answer with a session token (sent as a bearer token)."""
        # the name as `authenticate` reads it, so added spaces do not start a fresh count
        username = request.username.strip()
        address = http.client.host if http.client else "unknown"
        if not throttle.attempt(username, address):
            logger.warning("sign-in refused (too many attempts) for %r from %s", username, address)
            raise HTTPException(429, "too many failed sign-ins; wait a few minutes")
        with session_factory() as session:
            user = authenticate(session, username, request.password)
            if user is None:
                logger.warning("failed sign-in for %r from %s", username, address)
                raise HTTPException(401, "the user name or password is wrong")
            answer = {
                "token": make_account_session_token(user, signing_key),
                "name": user.username,
                "role": user.role,
            }
        throttle.succeeded(username, address)
        return answer

    @app.get("/auth/me")
    def me(who: Anyone) -> dict[str, object]:
        return {"name": who.name, "role": who.role, "open": is_open()}

    @app.get("/surveys")
    def surveys() -> list[dict[str, object]]:
        """The predefined samples with their bibcodes, aliases, parents and star counts."""
        with session_factory() as session:
            return list_surveys(session)

    @app.post("/surveys")
    def save_survey(request: SurveyRequest, who: Admin) -> dict[str, object]:
        """Make a survey or change its details (admin). `parent` is the key of the survey it is part of."""
        with auth_factory() as session:
            try:
                survey = upsert_survey(
                    session, request.key, alias=request.alias, name=request.name, bibcodes=request.bibcodes,
                    description=request.description, parent=request.parent,
                )  # fmt: skip
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            session.commit()
            logger.info("%s saved the survey %s", who.name, survey.key)
            return {"key": survey.key}

    @app.post("/surveys/{key}/members")
    def add_survey_members(key: str, request: MembersRequest, who: Admin) -> dict[str, object]:
        """Put stored stars in a survey (admin): the answer counts those added and lists names not stored."""
        with auth_factory() as session:
            survey = find_survey(session, key)
            if survey is None:
                raise HTTPException(404, f"no survey {key!r}")
            added, missing = add_members(session, survey, request.names, request.bibcode)
            session.commit()
            logger.info("%s added %d stars to the survey %s", who.name, added, survey.key)
            return {"added": added, "missing": missing}

    @app.get("/surveys/{key}/unresolved")
    def survey_unresolved(key: str, _who: Admin) -> list[dict[str, str | None]]:
        """Names the survey lists that have no star yet, to fetch or to cross-match (admin)."""
        with session_factory() as session:
            survey = find_survey(session, key)
            if survey is None:
                raise HTTPException(404, f"no survey {key!r}")
            return unresolved_names(session, survey)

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

    def bad_column(error: UnknownColumnError | UnknownSurveyError) -> HTTPException:
        if isinstance(error, UnknownSurveyError):
            return HTTPException(422, f"unknown survey {error}; see GET /surveys")
        return HTTPException(422, f"unknown column {error}; see GET /stars/columns")

    @app.get("/stars")
    def stars(
        request: Request,
        who: Anyone,
        q: Annotated[str | None, Query(description="part of a name, matched against every alias")] = None,
        sort: str | None = None,
        desc: bool = False,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        columns: Annotated[str | None, Query(description="comma-separated columns to return")] = None,
    ) -> JSONResponse:
        """Filter the group table. Besides the parameters above, any column name filters it: `min_<column>=5`
        and `max_<column>=9` bound a number, `has_<column>=true` needs a value, `<column>=value` matches
        exactly (`moving_group=field`), `survey=REASONS` keeps one survey (key or alias, subsets included) and
        `names=HD 1;HD 2` the stored stars with those names (users). A star with no value in a bounded column
        is left out. A guest may send only `survey`, `columns`, `sort`, `desc`, `limit` and `offset`."""
        guard_sample(request, who)
        with session_factory() as session:
            try:
                total, rows = query_stars(
                    session, columns=_column_list(columns), limit=limit, offset=offset,
                    **_filters(request, q, sort, desc),
                )  # fmt: skip
            except (UnknownColumnError, UnknownSurveyError) as error:
                raise bad_column(error) from error
        return JSONResponse(_json({"total": total, "offset": offset, "limit": limit, "stars": rows}))

    @app.get("/stars/points")
    def points(
        request: Request,
        who: Anyone,
        columns: Annotated[str, Query(description="comma-separated columns to return")],
        q: str | None = None,
        sort: str | None = None,
        desc: bool = False,
    ) -> JSONResponse:
        """Every matching star as one list of values per column (same filters as /stars, no paging)."""
        guard_sample(request, who)
        with session_factory() as session:
            try:
                data = star_points(session, _column_list(columns) or [], **_filters(request, q, sort, desc))
            except (UnknownColumnError, UnknownSurveyError) as error:
                raise bad_column(error) from error
        return JSONResponse(_json(data))

    @app.get("/stars.csv")
    def stars_as_csv(
        request: Request,
        _who: User,
        q: str | None = None,
        sort: str | None = None,
        desc: bool = False,
        columns: str | None = None,
    ) -> Response:
        """Every matching star as a CSV file (same filters as /stars, no paging)."""
        with session_factory() as session:
            try:
                text = stars_csv(session, _column_list(columns), **_filters(request, q, sort, desc))
            except (UnknownColumnError, UnknownSurveyError) as error:
                raise bad_column(error) from error
        return Response(
            text, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="stars.csv"'}
        )

    @app.post("/jobs", status_code=202)
    def start_job(request: JobRequest, who: Admin) -> dict[str, str | None]:
        writer = who.name
        name = clean_name(request.name)
        if request.action in ("refresh", "fit"):
            with session_factory() as session:
                stored_star(session, name)
        logger.info("%s started %s of %r", writer, request.action, name)
        work = work_for(request.action, name, request.max_age_days)
        return manager.submit(request.action, name, work, writer, request.max_age_days).as_dict()

    @app.post("/jobs/batch", status_code=202)
    def start_batch(request: BatchRequest, who: Admin) -> dict[str, object]:
        writer = who.name
        """Queue one job per name; they run a few at a time and the services' rate limits apply.

        `fetch` queues every name. `refresh` and `fit` queue the stored stars and list the others under
        `skipped`. A batch refresh keeps catalogs fetched recently (`max_age_days`, default `cache_days()`).
        """
        distinct = {name_key(n): clean_name(n) for n in reversed(request.names) if n.strip()}  # spacing, case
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
                    request.action, name, work_for(request.action, name, max_age), writer, max_age
                ).as_dict()
            )
        return {"jobs": queued, "skipped": skipped}

    @app.get("/ingest/sources")
    def ingest_sources(_who: Admin) -> dict[str, list[dict[str, str | None]]]:
        """What can be ingested: the verified catalogs, and the papers that have a curated table."""
        catalogs = [{"key": c.key, "name": c.name, "bibcode": c.bibcode} for c in default_catalogs()]
        papers = [
            {"key": bibcode_from_stem(path.stem), "name": path.stem}
            for path in sorted(CURATED_DIR.glob("*.csv"))
        ]
        return {"catalogs": catalogs, "papers": papers}

    @app.post("/ingest", status_code=202)
    def start_ingest(request: IngestRequest, who: Admin) -> dict[str, object]:
        """Queue one ingest job per star: take what a catalog or a paper says about each star (fetching it
        first if it is new), re-fit it, and add it to a survey if one is named (admin)."""
        distinct = {name_key(n): clean_name(n) for n in reversed(request.names) if n.strip()}
        names = list(reversed(distinct.values()))
        if not names:
            raise HTTPException(422, "no names given")
        if len(names) > MAX_BATCH:
            raise HTTPException(422, f"at most {MAX_BATCH} names in one ingest")
        if request.kind == "catalog" and request.source not in {c.key for c in default_catalogs()}:
            raise HTTPException(422, f"{request.source!r} is not a verified catalog; see GET /ingest/sources")
        with session_factory() as session:
            if request.survey and find_survey(session, request.survey) is None:
                raise HTTPException(422, f"no survey {request.survey!r}; see GET /surveys")
        source = f"{request.kind}:{request.source.strip()}"
        logger.info("%s started an ingest of %s for %d stars", who.name, source, len(names))
        jobs = [
            manager.submit(
                "ingest", name, work_for("ingest", name, None, source, request.survey), who.name,
                source=source, survey=request.survey,
            ).as_dict()
            for name in names
        ]  # fmt: skip
        return {"jobs": jobs}

    @app.get("/jobs/{job_id}")
    def job(job_id: str, _who: Admin) -> dict[str, str | None]:
        found = manager.get(job_id)
        if found is None:
            raise HTTPException(404, f"no job {job_id!r}")
        return found.as_dict()

    @app.get("/jobs")
    def recent_jobs(
        _who: Admin, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[dict[str, str | None]]:
        return [j.as_dict() for j in manager.recent(limit)]

    app.state.jobs = manager
    return app


def _limit_requests(app: FastAPI, per_minute: int) -> None:
    """Answer 429 to an address that sends more than `per_minute` requests. This machine is not limited:
    the dashboard and the health check call from it (the dashboard limits its own visitors)."""
    window = SlidingWindow(per_minute, 60)

    @app.middleware("http")
    async def limit(request: Request, call_next):  # noqa: ANN001, ANN202
        address = request.client.host if request.client else "unknown"
        # sign-ins are passed on by the dashboard under the visitor's address and have their own limit
        if address not in LOOPBACK and request.url.path != "/auth/login" and not window.add(address):
            return JSONResponse(
                {"detail": "too many requests; wait a minute"}, status_code=429, headers={"Retry-After": "60"}
            )
        return await call_next(request)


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

    DATABASE_URL (PostgreSQL, migrated first: `avalanchedb.migrate`) or AVALANCHEDB_DB (another SQLite file)
    picks the database, and AVALANCHEDB_API_TOKENS (see `avalanchedb.auth`) requires a token for starting
    jobs. With DATABASE_URL_READONLY too, requests read through that (a role that cannot write) and only the
    jobs write. AVALANCHEDB_JOBS=external makes this process only queue jobs; `avalanchedb.worker` processes
    run them.
    """
    engine = make_engine(database_url())
    init_db(engine)
    factory = make_session_factory(engine)
    tokens = tokens_from_environment()
    public = is_public()
    if public:
        with factory() as session:
            problems = public_problems(bool(tokens) or accounts_exist(session))
        if problems:
            raise RuntimeError("not safe to publish: " + "; ".join(problems))
    with factory() as session:  # the predefined surveys, and the stars of those the project holds
        try:
            sync_surveys(session)
            seed_members(session)
            session.commit()
        except Exception:  # noqa: BLE001 - a bad surveys file must not stop the API
            session.rollback()
            logger.exception("could not set up the predefined surveys")
    read_url = database_url("DATABASE_URL_READONLY")
    read_factory = make_session_factory(make_engine(read_url)) if read_url else factory
    external = os.environ.get("AVALANCHEDB_JOBS", "inline") == "external"  # a worker process runs the jobs
    manager = JobManager(factory, jobs_factory=jobs_session_factory(engine, factory), external=external)
    if not external:
        interrupted = manager.recover_interrupted()  # this process owns the jobs: none can still be running
        if interrupted:
            logger.warning("marked %d job(s) left over from the last run as failed", interrupted)
    return create_app(read_factory, jobs=manager, tokens=tokens or None, write_factory=factory, public=public)
