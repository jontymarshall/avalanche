# Avalanche: Stars and Circumstellar Disks Database + Dashboard

The project is called **Avalanche**. Its Python package, commands, environment variables and database use the
name `avalanchedb` (the repository is `avalanche`, formerly `dust_cloud`). `README.md` is the guide for users.

Local database of stars and their circumstellar (mainly debris) disks. The data is assembled from SIMBAD and VizieR
via `astroquery` and served through a FastAPI backend and a Plotly Dash dashboard.
See `PROJECT_CONTEXT.md` for the full decision log.

## Stack
- Python 3.12, managed with **uv** (`uv sync`, `uv run ...`).
- SQLAlchemy 2.x ORM on **PostgreSQL** (see PostgreSQL); this machine was switched on 2026-12-11, so
  `data/avalanchedb.sqlite` here is stale. SQLite remains the fallback with no database address, and what the tests use.
  Keep the SQL portable to both. Open the live database with `make_engine(database_url())`: `make_engine()` with no
  argument always opens the SQLite file.
- FastAPI (API), Plotly Dash (dashboard), astroquery (SIMBAD/VizieR), pandas/numpy.
- Users: a research group, fewer than 100k stars, run locally.

## Commands
```bash
uv sync                      # install deps into .venv
uv run pytest                # run tests (offline; network is mocked)
uv run ruff check --fix .    # lint
uv run ruff format .         # format
```

API: `uv run uvicorn avalanchedb.api:create_default_app --factory` (docs at /docs). No GET starts a job (unknown star: 404);
`POST /jobs {"action": "fetch"|"refresh"|"fit", "name": ...}`; filters on `/stars` are
`min_<column>`, `max_<column>`, `has_<column>=true`, `<column>=value`, `q=<name part>`, `sort`, `desc`, `limit`, `offset`,
`columns=a,b` (columns: `/stars/columns`, kinds: `/stars/schema`). `/stars/points?columns=...` gives every match as one
list per column (for plots) and `/stars.csv` every match as a CSV file; both take the same filters, without paging.
Tests use httpx (dev dependency) with fake resolver/query and an inline job executor.
**Login and roles** (`avalanchedb/auth.py`): a visitor is a **guest** (no sign-in), a **user** or an **admin**. Guest: `GET /star`, `/sed`,
`/surveys`, and `/stars` / `/stars/points` with `survey=<key or alias>` and no other filter (a guest sees only predefined samples; the dashboard
sends a guest the survey and the sort only). User: also every filter, `names=` (a list of stored stars), `/stars.csv`, and the dashboard's
JSON / CSV downloads. Admin: also `POST /jobs`, `/jobs/batch`, `/ingest`, `GET /jobs*`, `/ingest/sources`, `POST /surveys` and
`/surveys/{key}/members`, and the Administration page. Accounts are rows of `users` (salted scrypt hash, role, disabled flag;
`python -m avalanchedb.auth add-user|set-password|set-role|disable-user|list-users`, passwords of 10+ characters). `POST /auth/login` checks a password
(within 5 minutes: 5 failures for a name from one address, 20 from one address, 50 for a name: 429; `deployment.LoginThrottle`) and returns a session
token (name + expiry signed with `AVALANCHEDB_SECRET_KEY` and the account's password hash, 12 h, so a password change ends the sessions); the role is
read from the account on every request, so a disabled or demoted account loses access at once. API tokens (`AVALANCHEDB_API_TOKENS`, `name:sha256`; `python -m
avalanchedb.auth new <name>`) remain for programs and are admins. With no accounts and no API tokens the API is open and everyone is an admin
(`/health` shows `writes: open`); `avalanchedb.serve` refuses to listen beyond this machine in that state unless `AVALANCHEDB_ALLOW_OPEN=1`.
The dashboard keeps each visitor's session token in their own Flask session cookie (signed with `AVALANCHEDB_SECRET_KEY`; the old shared
`AVALANCHEDB_API_TOKEN` is gone) and every API call is made as that visitor (`dashboard/client.py`, `dashboard/account.py`). Hiding a page or button
is a convenience: the API checks the role again. Names are limited to 100 printable characters.
**Jobs** are rows of the `jobs` table (`models.JobRecord`: action, star name, status, message, who started it, created / started / finished times),
kept after they end, so a restart loses no history and the table is the audit trail. `JobManager.recover_interrupted()` (called by
`create_default_app`, i.e. only by the process that owns the jobs) marks jobs still queued or running as failed. A running job's progress
text is memory only. On SQLite the table is in its own file, `<database>.jobs.sqlite` (`jobs_session_factory`), because a job holds the main
file's write lock while it fetches and queueing another must not wait; on PostgreSQL it shares the database. SQLite connections wait up to
30 s for a lock and use WAL.
**Worker**: by default the API process runs the jobs on its own threads (inline). With `AVALANCHEDB_JOBS=external` it only queues them, and
`uv run python -m avalanchedb.worker` (any number, each with its own stable `AVALANCHEDB_WORKER_ID`, default "worker"; `AVALANCHEDB_JOB_WORKERS` jobs at
once each) takes the oldest queued job with an atomic claim (`JobManager.claim_next`), runs it (`avalanchedb/work.py`, shared with the API) and
takes the next. Progress is written to the table (except when the table shares one SQLite file with the jobs' sessions) so the API
shows it. At start-up a worker fails only the jobs its own previous run left running, never queued jobs or other workers' jobs; on
SIGTERM it finishes running jobs (`AVALANCHEDB_STOP_GRACE`, default 120 s). `/health` reports `queued_jobs` and `oldest_queued_seconds`
(a growing queue means no worker is running); `python -m avalanchedb.worker check` reads the heartbeat file (the Docker health check).
Jobs cannot be cancelled, and a job killed mid-run is marked failed, not retried.
**Switching this machine to PostgreSQL**: `uv run python scripts/switch_to_postgres.py` (app stopped, Docker Desktop running) puts a
random password in `.env`, starts the `db` container (published on 127.0.0.1:5432), migrates, copies the SQLite data, and writes
`data/database.url`, which `db.database_url` uses when neither `DATABASE_URL` nor `AVALANCHEDB_DB` is set. Delete that file to go back.
**PostgreSQL**: set `DATABASE_URL=postgresql://user:password@host/avalanchedb` (wins over `AVALANCHEDB_DB`; `db.database_url`, pool size
`AVALANCHEDB_DB_POOL`, default 10, connections tested before use). Its schema is changed only by Alembic migrations (`migrations/`,
baseline `0001`): `uv run python -m avalanchedb.migrate upgrade` on every deploy (`check`, `stamp` also exist, `avalanchedb/migrate.py`).
`init_db` never alters a server database and the API refuses to start on one that is not at the current revision. SQLite files
keep the automatic create-and-add-columns path. A change to `models.py` needs `uv run alembic revision --autogenerate -m "..."`
against a database at the previous revision (DATABASE_URL), a read of the file, and a commit; `tests/test_migrations.py` fails when
models and migrations differ. Free-text columns are `Text` (PostgreSQL enforces `String(n)`). `scripts/sqlite_to_postgres.py
<file>` copies a SQLite database (and its jobs file) into an empty migrated PostgreSQL and checks the row counts.
`scripts/postgres_roles.sql` makes `avalanchedb_app` (writes, for `DATABASE_URL`) and `avalanchedb_readonly` (`DATABASE_URL_READONLY`: requests
read through it, only jobs write); `scripts/backup_postgres.sh` takes a `pg_dump` and deletes old ones. Docker: `docker compose
--profile postgres up -d` adds the `db` and a daily `backup` service (steps in `docker-compose.yml`). `tests/test_postgres.py`
runs against a real server when `AVALANCHEDB_TEST_POSTGRES_URL` names a scratch database (verified 2026-11-04 on PostgreSQL 16: migrate,
copy, a SED-fit job, the read-only role).
Dashboard: `uv run python -m avalanchedb.serve` starts the API (:8000) and the dashboard (:8050) together; the pages only
work while both processes run (a page left open after they stop does nothing, and shows an API warning if only the API
is down). Or start them apart: the API as above, then `uv run python -m avalanchedb.dashboard` (http://127.0.0.1:8050/?star=HD%2010647; API at
`AVALANCHEDB_API_URL`, default http://127.0.0.1:8000; `AVALANCHEDB_DB=<file>` points the API at another SQLite file).
The dashboard is titled **Avalanche** (`app.SITE_NAME`, `SITE_TAGLINE`).
Dashboard pages: `/?star=HD%2010647` ("Single": one star; fetch / refresh / re-fit buttons for admins, JSON download for users),
`/sample` (was `/group`; the old address still works: a Surveys box (predefined samples; a guest always has one, REASONS first), a Names box (users:
paste names to see only those stored stars), Filters (users; they narrow the survey rather than replacing it), table, scatter and histogram of
any columns, CSV for users; a click on a scatter point opens that star), `/admin` (admins only: the "Batch jobs" card moved here from the
sample page, an "Ingest a paper or catalogue" card, and a Surveys card to make surveys and add stars; saving a new survey, one whose key and alias are unused, also adds the stored stars named in the box below) and `/login`
(`dashboard/batch.py`, `admin_page.py`, `account.py`).
**Surveys** (`surveys.py`, `config/surveys.yaml`, tables `surveys` and `survey_members`): the sample page's menu lists every defined survey, stars or not, subsets under their parent, read again on each visit (a guest starts on one with stars); a sample named by first author and year
(`Matra+2025`) with an optional alias (`REASONS`), bibcodes, and an optional `parent` (a subset: the stars of a subset are also in the survey above
it, so DEBRIS in full and its A-star, FGK-star and M-star papers are one survey with three subsets). `sync_surveys` copies the YAML into the
database and `seed_members` adds the stars of REASONS and SONS from the files the project holds; Cao+2023 gets its stars from the table import
(2023RAA....23h5002C). DUNES (Eiroa+2013) and DEBRIS (Matthews+2010, with subsets
Thureau+2014 A, Sibthorpe+2018 FGK, Lestrade+2025 M) got their stars on 2026-12-11 from the papers' star lists (GJ 3192A is the one unmatched name). The sample table has the columns `surveys`, `survey_aliases` and `survey_bibcodes` (the survey, its subsets'
parents and the papers). An **ingest** (`POST /ingest`, job action `ingest`, `jobs.source` / `jobs.survey`, `work.py`) takes one verified
catalog (`catalog:<key>`) or one paper with a curated CSV (`paper:<bibcode>`) for each named star: the star is fetched and fitted first if new,
the source is applied, the SED is re-fitted and the star is added to the survey if one is named. A paper with no curated CSV fails the job with a
message (its text is saved for curation).
**Rule: a survey is always complete.** When a catalog or paper is ingested for a survey, every star it names joins the survey even if the
source gives nothing but the name: a catalog with no match, a paper with no table or no row for the star, or a name SIMBAD does not know. The
job then ends "done" with a WARNING to cross-match the star by coordinates or an alternative name (`surveys.CROSS_MATCH_HINT`); a name SIMBAD
does not know is kept in `survey_unresolved` (migration 0006; `record_unresolved`, listed by `GET /surveys/{key}/unresolved`, counted as
`unresolved` in `/surveys` and shown on the sample page) and leaves the list when a star with that name joins the survey. The same holds for
`import_star_list.py --survey` and for the seeding of REASONS / SONS (names with no star yet are kept). Without a survey an ingest still fails
on an unknown name or a missing paper row. Labels that differ from SIMBAD's (REASONS `TYC93404371`, `HD216956C`) are kept as aliases of the star. Logic lives in plain functions (`render_star`, `step_job`, `view.py`,
`group.build_view`) so tests need no browser. Star-page tables fade rows that did not take part (photometry not used in the fit, catalogs with no match) and show failed
catalog queries in red; a VizieR query's notes give its catalog id, and stored VizieR errors are short ("vizier.nao.ac.jp:
VizierError: database unavailable or catalog not hosted"). Fluxes are written in fixed notation (`view.flux_text`) and no number uses exponents. The fractional luminosity is
shown in units of 10^-6 everywhere (`labels.DISPLAY_EXPONENTS`: tables, plots, menus) and stored as the actual value.
The star page's disk block takes f_d, temperature, radius and dust mass from the main belt of the resolved-radius dust
model, else of the modified blackbody, never the assumed-radius model (`view.disk_model`; "Disk values from" says which).
Star-page SED fits are two tables, "Modified blackbody" (the `free` kind: T, R_bb, f_d, mass, λ0, β) and "Dust model (artefact)"
(assumed and resolved radius: T, R, f_d, mass, q, a_min); the "Download JSON" file leaves out the alias list (database id and
`main_id` only).
The sample columns `disk_size_exponent` (q) and `disk_amin_um` (a_min) come from the dust model's main belt: the
resolved-radius fit, else the assumed-radius one (`disk_model_radius` says which; `db._dust_model_columns`). Plots using
them draw resolved-radius stars filled and assumed-radius stars hollow (stacked bars in the histogram).
`dashboard/labels.py` gives columns readable names, units and power-of-ten
scales (axes read "Disk fractional luminosity (×10⁻⁶)"); menus (`group.menu_columns`) leave out error columns (`*_err_*`, `*_lower`, `*_upper`), true/false flags, the parallax and
every distance except the adopted `distance_pc`, duplicates of adopted values (proper motion, age, mass, Teff) and
photometry (the Stromgren indices); text columns appear only where categories make sense (columns, sort, colour).
uv was installed by winget. If `uv` is not on PATH, restart the shell.

Network: this machine cannot reach the CDS (Strasbourg) servers. The defaults are the Harvard mirrors, `simbad.harvard.edu` and
`vizier.cfa.harvard.edu` (both answer over HTTPS, checked 2026-11-18); set `AVALANCHEDB_SIMBAD_SERVER` / `AVALANCHEDB_VIZIER_SERVER` for the CDS
ones (`simbad.cds.unistra.fr`, `vizier.cds.unistra.fr`). Other VizieR mirrors need plain HTTP and hold fewer catalogs:
`AVALANCHEDB_VIZIER_SERVER=vizier.nao.ac.jp,vizier.china-vo.org AVALANCHEDB_VIZIER_SCHEME=http` (servers are tried in turn).
Mirrors hold different catalogs and report a down database as an empty table with an error inside, which
`ingest/vizier.py` records as a fetch with status "error", never "no_match". Gaia DR3 is read instead from the ESA archive over
TAP (`service: tap` in catalogs.yaml; HTTPS works), with sources moved back to J2000 by proper motion before
matching. `scripts/verify_catalogs.py <mirrors>` checks catalogs.yaml against live VizieR (2026-10-30; with the Harvard defaults, 2026-11-18: Pan-STARRS1, GLIMPSE and TD-1 verified, GLIMPSE's columns are `F(3.6)` etc., TD-1 positions are epoch 1950 and its unit is right: Vega 2740 A = 782 Jy). The Harvard VizieR mirror fails some exact cones every time with "Postgres connect error" (shown as "database unavailable"), so a retry moves the cone centre by 1e-6 degrees (`vizier.RETRY_NUDGE_DEG`).
SIMBAD matches names case- and whitespace-insensitively, but only registered identifiers: `HD 10647` works,
`q1 Eri` does not (SIMBAD calls it `* q01 Eri`). Live-verified for the resolver on 2026-10-29.

## Docker
`docker compose up --build` runs the API (:8000) and the dashboard (:8050) in one container (`Dockerfile`,
`docker-compose.yml`; python:3.12-slim, uv with the lock file, non-root user, health check `python -m avalanchedb.serve check`).
`./data` on the host is mounted at `/app/data` and holds `avalanchedb.sqlite`. The SED fit needs no PHOENIX model files: the binned
grid (2.4 MB) is committed as `config/phoenix_grid.npz` and copied into the image, with its SHA-256 in `config/phoenix_grid.sha256`
(`phoenix.load_grid`: `data/phoenix_grid.npz` if present, else the committed copy, checked, else built from `data/phoenix/`, else a
clear error). Rebuild it from the 3.5 GB files only to change the grid, then update the checksum.
Compose passes `AVALANCHEDB_SIMBAD_SERVER`, `AVALANCHEDB_VIZIER_SERVER`, `AVALANCHEDB_VIZIER_SCHEME`, `ADS_API_TOKEN` and the
`AVALANCHEDB_FETCH_WORKERS` / `AVALANCHEDB_JOB_WORKERS` / `AVALANCHEDB_CACHE_DAYS` settings from the shell or a `.env` file. There is no
login unless tokens are set (see Login), so the ports are published on 127.0.0.1 only. Run exactly one `avalanchedb` container (inline mode
it owns the jobs and fails any left over from the last run at start-up); with `AVALANCHEDB_JOBS=external docker compose --profile worker up -d`
a `worker` container (same image, `python -m avalanchedb.worker`) runs them instead. `AVALANCHEDB_DATA_DIR` moves the data folder.
`avalanchedb.serve` listens on `AVALANCHEDB_HOST` (default 127.0.0.1) and serves the dashboard with waitress.
The image is built in two stages from `python:3.12-slim` pinned by digest (update steps in the Dockerfile; git and the build tools stay in
the first stage; `pyphot` is the extra `filters`, left out of the image, 1.21 GB since 2026-12-11, mostly numba/llvmlite, scipy, pandas, plotly; the build leaves out matplotlib (listed by
miepython, unused) and deletes the libraries' test suites (not `astropy/tests`, which astropy imports), source maps, type stubs and C
sources: 1.55 GB without that. Checked in the trimmed image: fit and fetch jobs, API, star and sample pages, PDF text). `avalanchedb` and `worker` run as uid 10001 (`AVALANCHEDB_UID`; on Linux `./data` must be writable by it) with a read-only root
filesystem (only `/tmp` and `/app/data` are written; HOME and the numba / astropy caches are in `/tmp`), no capabilities, no new
privileges, a process and memory limit (`AVALANCHEDB_MEM_LIMIT`, default 6g), an init process and size-capped logs. **Built and run 2026-11-04**
(Docker Desktop, Windows): both containers healthy, a fit queued through the API ran in the worker, writes outside `/tmp` and `/app/data`
refused, no capabilities. Not tried: the `db` and `backup` services, Linux bind-mount permissions, a proxy in front.

## Public deployment (`deploy/`, `docs/DEPLOYMENT.md`, 2026-12-13)
`deploy/docker-compose.yml` (project `avalanche`, separate from the local `docker-compose.yml`): Caddy (HTTPS; the only published ports, 80 / 443),
the app, a worker, PostgreSQL on an internal network, a one-shot `migrate` and a daily `backup`. The app uses `avalanchedb_app` /
`avalanchedb_readonly` (made by `deploy/db-init.sh` on a new database); secrets are in an env file outside the repo
(`scripts/make_production_env.py`). The API is published under `/api/` only with `AVALANCHE_PUBLIC_API=on`.
`AVALANCHEDB_PUBLIC=1` (`deployment.py`): refuses to start without a 32+ character secret key and an account or token, is never "open", Secure
cookies, no `/docs`, `X-Forwarded-For` trusted, `AVALANCHEDB_RATE_LIMIT` (600 requests a minute per address). Never set it on a copy whose ports
others can reach without the proxy. A new inline script, or anything loaded from another site, must be allowed in `deploy/Caddyfile`'s content
security policy. Run for real 2026-12-13 on Docker Desktop with a copy of the data (fit job, sign-in, API route, roles, throttle, restore); not yet
on a Linux server or with a real certificate. The remaining security gaps are listed in `docs/DEPLOYMENT.md`.

## Static copy (`static/`, for jontymarshall.github.io/avalanche/, 2026-12-13)
`uv run python static/export.py` (database running; read only) writes the stars of the predefined surveys (`--all`: every
star) to `static/site/data/` (not in git) for a page with no server, sign-in or jobs; see `static/README.md`.
`static/publish.py` copies it into the sibling website repository (commit and push there to publish). Its star pages
use the dashboard's `view.py` and `figures.py`; the filters and plots are a separate copy in `static/site/app.js`.

## Architecture
```
config/catalogs.yaml        catalog → VizieR ID (or TAP table), columns, units, parameter names
src/avalanchedb/models.py        SQLAlchemy schema (stars, aliases, catalog_fetches, measurements, photometry, disks)
src/avalanchedb/db.py            engine/session factory, init_db() (also adds columns an older SQLite file lacks)
src/avalanchedb/migrate.py       Alembic migrations (migrations/): upgrade / check / stamp for PostgreSQL
src/avalanchedb/catalogs.py      load and validate catalogs.yaml
src/avalanchedb/ingest/          simbad.py (resolver), vizier.py (catalog fetch), pipeline.py, limits.py (rate limits per service)
src/avalanchedb/ingest/papers.py get_data_from_pdf(session, objects, bibcode): load one paper's curated CSV (config/papers/)
src/avalanchedb/filters/         library.py (filter curves in config/filters/), bands.py (band name -> filter -> weights),
                            svo.py (download), alma.py (spectral-window filters); python -m avalanchedb.filters missing
src/avalanchedb/sed/             phoenix.py (model grid), stellar.py (Teff/R/L fit, mass), disk.py (3 disk fits), fit.py (store)
src/avalanchedb/deployment.py    public mode, request and sign-in limits
src/avalanchedb/services.py      get_or_fetch_star(), refresh_star(), adopt_astrometry(), query_stars(), star_detail()
src/avalanchedb/jobs.py          JobManager: queue, claim and run fetch / refresh / fit jobs (jobs table), one session each
src/avalanchedb/work.py          make_work(): what a fetch, refresh or fit job does (used by the API and the worker)
src/avalanchedb/worker.py        `python -m avalanchedb.worker`: runs queued jobs in its own process
src/avalanchedb/api.py           FastAPI: /star/{name}, /sed/{name} (plot curves), /stars (filters), /jobs, /health
src/avalanchedb/sed/curves.py    sed_curves(): photometry points and fitted curves rebuilt from stored values (no refit)
src/avalanchedb/dashboard/       Dash: app.py (routing, single-star page `/`), group_page.py (layout + callbacks of `/group`),
                            group.py (filters, table, scatter, histogram), client.py (API client), view.py (text/rows),
                            figures.py (SED figure), assets/style.css. Reads only through the API.
tests/                      pytest; recorded/fixture API responses, no live network
```

**Importing a table of stars**: `uv run python scripts/import_star_list.py <file.csv>` (`ingest/starlist.py`) fetches every star named in the
first column (text between `$` signs, a LaTeX footnote mark, is stripped first; repeats, and stars already stored under any
spelling, are skipped, so it can be rerun) and adds a line per name to `data/import_<file>.csv`. One worker on SQLite (one writer;
two gave "database is locked"), about 40 s a star. **A star new to the database is fitted straight away**
(`get_or_fetch_star(..., fit=fit_star_sed)`: the fetch job, the import script (`--no-fit` skips it); a failed fit is logged and
the star stays; a star already stored is never refitted by a fetch). `uv run python scripts/fit_stars.py [--all] [--retry-failed]`
fits every stored star with no fit (about 5 s each, resumable, report in `data/fit_report.csv`).

## Fetching: concurrency, rate limits, cache
A star's catalogs are queried at the same time (`vizier.fetch_all_catalogs`: up to `AVALANCHEDB_FETCH_WORKERS`, default 6, threads
that only do network work; results are stored one by one on the calling thread, which owns the session). Every request goes
through the limiter of its service (`ingest/limits.py`): `simbad`, `vizier:<mirror host>`, `tap:<host>`; defaults 0.3 s
apart / 2 at once (SIMBAD), 0.2 s / 3 (each VizieR mirror), 0.5 s / 2 (each TAP archive); override with
`AVALANCHEDB_RATE_SIMBAD|VIZIER|TAP="<min interval s>,<max concurrent>"`. Background jobs run `AVALANCHEDB_JOB_WORKERS` (default 1 on
SQLite, which has one writer; 2 on PostgreSQL) at a time and report progress ("7 of 22 catalogs (allwise)"). `refresh_star(max_age_days=N)` keeps catalogs fetched within
N days that did not fail (errors are always retried); the API's single refresh queries everything unless `max_age_days` is
given, and `POST /jobs/batch` (one job per name; refresh and fit skip unknown stars) uses `AVALANCHEDB_CACHE_DAYS` (default 30).

## Data model rules
- Canonical identity: SIMBAD `oid` (unique) + `main_id`. Every queried name is stored in `aliases`. Lookups use
  `avalanchedb.names.name_key` (stored as `aliases.name_key`, migration 0003, back-filled for SQLite files at start-up): it ignores
  case, spaces (`HD10647`), leading zeros, `*` / `V*` / `NAME` prefixes, Greek letters (`alpha` / `α` -> `alf`) and constellation
  names (`Ceti` -> `Cet`), so `HD10647`, `hd 010647` and `* q1 Eri` find the stored star; an exact alias still wins. Name
  comparisons for jobs, batches and paper / SONS / REASONS labels use the key too.
- Fetching a star (`services.py`): Gaia DR3 first (it gives the proper motion), then the other verified catalogs, each
  searched at its `epoch` (the star's J2000 position moved by its proper motion) so fast movers still match.
  Surveys span years, so a VizieR match radius grows by the proper motion times `epoch_uncertainty_yr`
  (`vizier.catalog_for_star`), and the Gaia TAP search also takes sources above 1500 mas/yr within 200"
  (2026-12-11: HD 16160, 2.3"/yr, missed Gaia, 2MASS and Tycho-2).
  `adopt_astrometry` then sets the adopted parallax, distance (1000/parallax, asymmetric errors) and proper motions.
- `stars` holds **adopted** values. Raw per-catalog values stay in `measurements`.
  - Parallax: Gaia DR3, else Hipparcos, else Gaia DR2 (`parallax_source`). `distance_pc` is implied by the adopted parallax.
  - Proper motions come from Gaia DR3.
    SIMBAD's proper motion is stored apart (`stars.simbad_pm_*`, migration 0004) and only moves a catalog's search position
    (`vizier.position_at_epoch`) for a star with no Gaia proper motion; it is never adopted.
  - `lstar`, `rstar`, `tstar`, `mstar` (L_sun, R_sun, K, M_sun) are calculated internally by a least-squares fit
    of the photometry to stellar models.
- Uncertainties on stars and disks are asymmetric: `_err_lo` and `_err_hi` columns hold positive 1-sigma values in
  the same unit, so the interval is [value - err_lo, value + err_hi]. Symmetric catalog errors are stored with lo = hi.
  `measurements` and `photometry` keep a single `error` / `flux_err_jy`.
- On disks, the T_dust errors propagate into the R_bb and f_d errors. `width_is_upper_limit`, `aspect_ratio_is_upper_limit`, `inclination_is_upper_limit` and `inclination_is_lower_limit` mark the value as a
  limit.
- `measurements` is long format: one row = one value of one parameter from one catalog, with error, unit,
  catalog, bibcode and fetched_at. Never drop provenance.
- Photometry columns in `catalogs.yaml` are either magnitudes (`zero_point_jy`) or fluxes (`flux_unit`: Jy or mJy).
  Optional `transform` (e.g. `tycho2_to_johnson`) and `require_positive` (AKARI) are applied at ingest. Photometry
  definitions come from `sed_catalog_search()` in pysed.py (github.com/jontymarshall/pysed).
  A `limit_column` ('<') marks upper limits; check a new catalog for one. Chen+2014 (`l_F13`, `l_F31`, `l_F70`) was
  read without them until 2026-12-11, and limits fitted as detections gave fractional luminosities up to 5000.
- `photometry` is a specialised long table (band, wavelength_um, flux_jy, error, upper limit) used for SEDs.
  Store fluxes in Jy and wavelengths in microns. Convert magnitudes at ingest using the zero point in the config.
- `catalog_fetches`: one row per (star, catalog) query with status matched / no_match / error, matched
  source_id, separation and candidate count. Catalog-derived rows link to it via `fetch_id`. A refresh deletes
  the fetch, which cascades to its rows. Rows with `fetch_id = NULL` are derived or manual and survive a refresh.
- `disks` holds derived and literature disk properties (f_d, T_dust, R_bb, dust mass) and the adopted inclination and
  position angle, set by `db.update_disk_orientation` from the observations: mm first, then scattered light.
  At most one row per star has `is_primary` (enforced by a partial unique index).
- `disk_observations`: resolved geometry (radius, width, aspect ratio, inclination, PA; for scattered light a peak
  radius and inner/outer power-law slopes, not a width). One row per instrument/source and `regime`
  (scattered_light, thermal_ir, far_ir, mm), because one disk can be resolved differently at different wavelengths.
  Each survey may add its own `disks` row; the group view uses the observations of all disk rows sharing the primary
  disk's `component`. It shows one row per regime as `disk_<regime>_*`: the `is_adopted` row if flagged (one per disk and
  regime), else the `source` earliest in the catalog priority.
- `db.wide_table()` builds the group-view table: a pivot of `measurements` plus the primary disk as `disk_*`
  columns. The fitted disk values (`db.FITTED_DISK_FIELDS`: f_d, T_dust, R_bb, dust mass, lambda0, beta) come from the
  star's `sed_fit` disk row whichever disk is primary, because REASONS / SONS stars have a literature primary disk with none. When catalogs disagree, the one listed first in `catalogs.yaml` wins. No quality flags are stored (decided).

## Paper ingestion
`get_data_from_pdf(session, ["HD 10647", ...], "<bibcode>")` handles one paper per call and any number of objects.
It loads the requested objects' rows from the reviewed `config/papers/<bibcode>.csv`, else from the machine-read
`data/papers/<bibcode>.csv`. With neither (decided 2026-12-10), it downloads the PDF from arXiv (found through ADS,
`ADS_API_TOKEN`; certificates are checked with the operating system's store because ADS omits its intermediate
certificate; or pass `pdf_path`), and passes the PDF's text (pdfplumber) to **Claude Code** (`claude -p`, `ingest/extract.py`;
decided 2026-12-11: the API cost too much per paper), then writes the machine-read CSV and loads it straight away. Claude Code
runs with no tools (the paper is untrusted), `--safe-mode`, a JSON schema, model `claude-sonnet-5-5` (chosen 2026-12-11; `AVALANCHEDB_CLAUDE_MODEL`;
`AVALANCHEDB_CLAUDE_BIN`, `AVALANCHEDB_CLAUDE_TIMEOUT` 900 s). It uses the plan of whoever signed it in (`/login`, or
`CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`); `ANTHROPIC_API_KEY` is hidden from it unless
`AVALANCHEDB_CLAUDE_USE_API_KEY=1`. Anthropic's terms do not allow a service to run other people's requests on a Free / Pro / Max
login (code.claude.com/docs/en/legal-and-compliance, read 2026-12-11): a shared deployment uses an API key, or papers are read
locally and their checked CSVs committed to `config/papers/`. Docker: `INSTALL_CLAUDE_CODE=1 docker compose build` adds it
(apt, signing key checked). One reading per paper (a lock; a failure is not retried for 10 minutes). Only measured values are
asked for (fluxes, resolved geometry, eccentricity, age). If it cannot be read, the text is saved and the status is
"needs_extraction" with the reason. Machine-read CSVs are unreviewed (note column "machine-read"): correct and re-ingest, and
move to `config/papers/` and commit once checked; refreshes apply both folders (reviewed wins). Only numbers and citations are
stored, never paper text. Tests never run Claude Code (`tests/conftest.py`). Run for real 2026-12-11 (Claude Code 2.1.341, Pro login,
2026MNRAS.545f2221M: 264 radius / FWHM rows from 132 stars in 5 minutes, all equal to Table A1; about 44k tokens in, 46k out).
The Docker install is not yet built.
Models compared on the same paper, 2026-12-11: with a prompt that spells out radius_au against peak_radius_au, zero errors and
split upper / lower error lines, Sonnet 5.5 and Haiku 5.5 both matched all 264 values (list-price equivalents US$0.59 and $0.04,
Opus $1.28 with the earlier prompt). Before that Haiku filed every radius as a peak radius. One paper, one table layout, and
the prompt was tuned on it.
Values the code derives itself after ingestion are not taken from papers: dust temperature T_dust, λ0, β, R_bb, f_d,
dust mass and the stellar parameters (lstar, tstar, rstar, mstar). Leave them out of the CSVs. Goal: the code fits the
SED itself and produces one self-consistent set of these values; paper values are not a source for them.
(Done by `avalanchedb/sed/`; the REASONS ingest leaves these columns out.) Values are filed under `source_key` (default `paper_<bibcode>`).

**Ducati (2002)** (`ducati2002`, II/237, added 2026-12-10): Johnson U to M for bright stars; all its points are left out of a star's fit when the fit is poor with them and good
without (`left_out_bands` = `ducati2002:*`: combined binary light for gam Vir, wrong values for Ross 128) (128 of the stored stars matched). Columns
are V and colours (`relative_to: Vmag` in catalogs.yaml); errors are the dispersions of J-M (`error_scale: 0.01`) floored at
`min_error` 0.05 mag (U 0.15), our assumption. N is not read. Data / model medians were within 5% except U (0.88). Database copy
from before: `data/avalanchedb.before-ducati.sqlite`.

**Cotten & Song (2016)** (`cotten2016`, J/ApJS/225/15/table5, added 2026-12-11): a literature compilation for 1724 infrared-excess
stars. Every measured flux is stored with its own bibcode (`reference_column` + `config/catalog_references/cotten2016.csv`); the predicted
fluxes and the authors' T* and R* are not read. It has no limit flag: a MIPS / PACS / SPIRE / IRAS value without an uncertainty is stored
as an upper limit (`no_error_is_limit`). Its WISE and IRAS values are copies and are never fitted; its MIPS / PACS / SPIRE values count
as paper values (colour corrected), replace the Herschel point-source catalogs in the same filter, and are left out where another source
already has that measurement (`fit.drop_compiled_copies`). `Spitzer.MIPS160` (3 stars) has no filter curve.

## Spitzer IRS spectra
`ingest/irs.py` and `scripts/export_irs_spectrum.py "<star>"` take a star's merged 5-38 micron spectrum from the IRSA IRS
Enhanced Products (TAP table `irs_enhv211`, then the `.tbl` it links; CASSIS is behind a bot check and is not used), drop
flagged points, and bin it into 14 log-spaced points (inverse-variance mean; the error is the larger of the propagated error
and the scatter / sqrt(n)). They go to `config/papers/IRSA-IRS-Enhanced.csv`, a standard paper CSV (bands `IRS.<wavelength>um`,
source key `paper_IRSA-IRS-Enhanced`), loaded by every refresh of the star. Done so far: HD 10647. `config/papers/2021MNRAS.506.1978L.csv`
holds the Lovell et al. (2021) Table 4 values that the database lacked (ALMA Band 7 856 micron, ATCA 6.76 mm, SPIRE 504 micron).
Where binned IRS points exist, the Chen+2014 IRS13/IRS31 band averages (made from the same spectrum) are left out of the fit.

## SED fitting (`avalanchedb/sed/`)
`fit_star_sed(session, star)` (and `fit_all_stars`) is the only source of lstar/rstar/tstar/mstar, T_dust, R_bb, f_d,
dust mass, lambda0 and beta. Needs the star's adopted distance and its photometry. Uses lmfit throughout; errors are
16th/84th percentiles of draws from the fit covariance plus the distance and luminosity errors. Disk fits draw through
`sed/errors.py` (2026-12-11): shape parameters from their covariance (one the data cannot constrain is held and gets no
error, noted in `sed_fits.message`; out-of-range draws are discarded) and amplitudes solved from the data for each draw.
Never draw all parameters at once and clip them: that gave f_d errors up to 10^15 x 10^-6.
Priors are not widened by a poor fit's reduced chi squared, and where the upper error on f_d would pass 1 no error is
given for f_d or the mass.
- **Star**: PHOENIX-ACES grid in `data/phoenix/` (binned and cached to `data/phoenix_grid.npz` on first use), fitted to
  0.3-4 micron photometry; R from the angular size and distance, L = 4 pi R^2 sigma T^4. Extinction: none within
  100 pc, else the pysed rule (Av = distance in kpc, Fitzpatrick 1999). Stored on `stars`, with a `stellar_fits` row.
  The fit also sets **log g and [Fe/H]** (`stars.logg`, `stars.feh`, with `_err_lo` / `_err_hi`): the grid is interpolated
  between its nodes and both are fitted with Gaussian priors (log g around the Gaia GSP-Phot value, sigma 0.3, or 4.4 +- 0.5
  without one; [Fe/H] 0 +- 0.3), because photometry alone barely constrains them and, free, they inflate the Teff and
  radius errors tenfold. The `stellar_fits.message` records the priors. Treat log g and [Fe/H] as prior-dominated unless
  their errors are well inside the prior width. The Gaia `logg_gspphot` only starts the fit and is hidden from the menus.
- **Bad points** (`stellar.fit_star_without_bad_points`, 2026-12-10): when the 0.3-4 micron fit has chi2/dof above 10,
  **Gaia first**: one Gaia band is left out if that alone gives chi2/dof of 10 or less and halves it, and only while a
  non-Gaia optical point (below 1 micron) is there to check against (`stellar_fits.left_out_bands`, migration 0008; 13
  stars; 6 bright stars with only Gaia in the optical stay poor, e.g. alf CrB). **Then near-infrared excess**: retried
  up to 3.0, 1.9 and 1.4 micron (dropping W1; Ks; H). A retry is taken only if nothing
  it leaves out lies more than 10% below its model, something lies at least 20% above, and chi2/dof halves. The cut is
  stored in `stellar_fits.max_wavelength_um` (migration 0007) and in the message; the points left out are shown as unused,
  and no fit models their excess (the disk fits start beyond 4 micron). Applied to the database: 32 stars use a cut, 21 of
  them now have chi2/dof of 10 or less; after the Gaia rule 50 stars are still above 10. HD 113766A (same photometry as HD 113766) was
  removed from the database and its names moved to HD 113766 (copy before both: `data/avalanchedb.before-near-ir.sqlite`).
- **Bad W2** (`stellar.bad_w2_position`, 2026-12-10): for a poor stellar fit (chi2/dof above 10, or points left out) with W1 at
  least 20% above the star, W2 is left out of the disk fits (and shown as unused) if it lies at least 20% further above the
  star than W3 does; a rising excess is dust and stays. It is recorded in `stellar_fits.left_out_bands`. 5 stars: HD 46273,
  eps02 Lyr B, AT Mic, HD 4378 (now too few points for a disk fit), HD 46375. W1 itself is not removed.
- **Model grid** (`sed/grids.py`): `AVALANCHEDB_MODEL_GRID=btnextgen` (the default since 2026-12-10) or `phoenix` picks the stellar model grid; both have the
  `PhoenixGrid` layout and `grid.name` is recorded in `stellar_fits.model_grid`. BT-NextGen (Allard et al., AGSS2009; `sed/btnextgen.py`, built
  from the SVO `.tgz` of models by `scripts/build_btnextgen_grid.py`, about 15 minutes, committed as `config/btnextgen_grid.npz`, 11.7 MB, SHA-256
  in `config/btnextgen_grid.sha256`) covers Teff 3000-30000 K (92 values), log g 3.0-5.0 and [M/H] -0.5 (alpha +0.2: the only complete set), 0.0 and
  +0.5, binned to 2540 log-spaced bins of 0.05-1000 micron. The 108 nodes at log g 5.0 above 10000 K do not exist in the files and are extrapolated
  from log g 4.0 and 4.5 (`grid.filled`). Tested 2026-12-10 on a copy of the database (not applied to it): HD 10647 changes by 0.1 sigma or less
  (Teff 6216 -> 6276 K, L 1.553 -> 1.547); stars pinned at PHOENIX's 12000 K ceiling move off it (* 1 Per: Teff 29400 K, L ten times higher,
  chi2/dof 604 -> 2.9) but those at the 3000 K floor stay there (BT-NextGen starts at 3000 K too). BT-NextGen is now the default and the
  database is refitted with it (2026-12-10: 1,080 stars fitted, 15 with too few points, 4 with no distance; 91 of the 96 stars that sat at PHOENIX's 12000 K
  ceiling moved above it, 6 stars now sit at 30000 K and 9 at the 3000 K floor). A fit that fails (`too_few_points`, `no_distance`) now clears the star's
  Teff, radius, L, log g, [Fe/H] and the MIST / main-sequence mass and age (`fit.clear_fitted_star_values`), so no earlier fit's values stay beside the status (`uv run python scripts/fit_stars.py --all`; the PHOENIX fits are kept in `data/avalanchedb.before-btnextgen.sqlite`).
  The SED curves on the star page are rebuilt with the default grid, so a star fitted with the other grid shows slightly different curves.
- **Mass and age**: mass from Gaia FLAME (`gaia_dr3_apsis` catalog), else MIST isochrones (`sed/mist.py`), else
  the main-sequence mass-luminosity relation (`mstar_source` says which). Age from FLAME, else MIST (`age_source`), never
  overwriting an uploaded age. MIST v1.2 (vvcrit 0.4, [Fe/H] -4 to +0.5) is binned into the committed `config/mist_grid.npz`
  (6 MB, SHA-256 in `config/mist_grid.sha256`; rebuild with `scripts/build_mist_grid.py` from the 221 MB
  `MIST_v1.2_vvcrit0.4_basic_isos.txz`, waps.cfa.harvard.edu/MIST, extracted to `data/mist/`). The fitted Teff and L are
  compared with the isochrone points of the nearest [Fe/H] (errors floored at 0.01 dex in Teff, 0.03 dex in L); the prior is
  mass interval x Salpeter IMF x flat in age; mass and age are the weighted median and 16/84 percentiles. A main-sequence
  star's age is loose (Sun-like: about +-3 Gyr): read the errors. Stars off the grid (white dwarfs) fall back to the
  main-sequence relation and no age. `moving_group` defaults to "field".
- **Disk**: fitted to the flux left after subtracting the star, three ways (`sed_fits` table):
  `free` (a modified blackbody, temperature fitted, radius = R_bb = (278.3/T)^2 sqrt(L)), `assumed_radius` (belt at
  R = R0 L^gamma from REASONS, Matra et al. 2025: R0 = 92 au, gamma = 0.14, confirmed) and `resolved_radius` (belt at a
  resolved, non-limit radius in `disk_observations`, mm then far-IR). The free fit also fills a `method="sed_fit"` row
  in `disks`. The free blackbody's dust mass needs a measurement at 800 micron or longer (kappa = 1.7 cm^2/g at 850 micron).
  Its temperature cannot go below Wien's law for the longest detection 3 sigma above the star, T = 2898 um K / wavelength
  (`disk.wien_limit`, decided 2026-12-11; never below 8 K): without it, data stopping short of the peak gave very cold disks
  brighter than their stars. A fit resting on the limit says so in `sed_fits.message`.
- **Too cool for the grid** (`fit.star_too_cool_for_the_grid`, decided 2026-12-12): a stellar fit on the coolest model
  (3000 K) with chi2/dof above 10 gets no disk fits (all three `sed_fits` rows are `poor_star_fit`, with no values), because
  the model's mismatch was read as dust (M dwarfs with fractional luminosities above 1000). The stellar values are kept.
- **Dust model** (`sed/dust.py`, the `assumed_radius` and `resolved_radius` fits; `sed_fits.model = "artefact"`):
  artefact (github.com/jontymarshall/artefact, installed from git, pinned in uv.lock) gives Mie absorption of astronomical
  silicate (`config/optical_constants/astrosil.lnk`, from the artefact repo) and the temperature of each grain size at each
  radius of the belt, heated by the fitted star's own spectrum. A uniform annulus of the observed width (`resolved_width`;
  else 0.7 x radius, the REASONS median) is built once per star (`build_basis`, a second or two); a size distribution is then a
  weighted sum of per-grain spectra, so lmfit fits the dust mass (all grains up to 3 mm, fixed; the mass depends on it: 1 mm gives 20% less, 10 mm 40% more for HD 10647), the size exponent q (dn/da ~ a^q)
  and the smallest grain size, with Gaussian priors (q = -3.5 +- 0.5; amin around the blow-out size 0.8 L^0.75 micron, +-0.5
  dex; read their errors against these). Stored: `size_exponent`, `amin_um`, `amax_um`, `width_au`, `temperature_k` (the
  emission-weighted mean grain temperature), `fractional_luminosity`, `dust_mass_mearth`. **Inner belt**: with 8 or more
  detections beyond 4 micron a second belt (own radius, 0.5 sqrt(L) au to 0.6 x the main radius, and mass; same grains and
  width 0.7 x radius) is fitted jointly and kept only if the BIC improves by 10 (`InnerBelts`: artefact is run at 7 radii and the
  flux interpolated); it is stored as a `sed_fits` row with component `inner` and drawn as the second component. The
  main belt's numbers are then those of the joint fit. No warm blackbody is added, and scattered light is not modelled. artefact 0.0.7 (commit 297709a, 2026-11-03) fixed two things we found in 0.0.6: its q is now
  the exponent of dn/da (the same as ours), and its emission scale factor now conserves energy (N pi a^2 Qabs B(T) / d^2; we
  check it against the geometric cross-section), so its own emission is used and `build_basis` refuses an older version.
  artefact 0.1.0 (commit 3133cf0, 2026-11-17) is a package (`core`, `fitting`, `image`, `phoenix`, shipped data) instead of one module; the `RTModel`
  calls used here are unchanged and HD 10647 gives identical numbers (chi2 78.1/26, q -3.90, a_min 4.37 micron, M 0.0234 M_earth). Its first commit (3133cf0)
  failed to import (`@jit` not imported); fixed upstream in eb235c9, which is what uv.lock holds.
  Update with `uv lock --upgrade-package artefact`. Beyond the model's 3 mm grid (ATCA, VLA data) the model is continued along its last slope (`_model_at`). Plot curves are rebuilt from the stored values (`curves._dust_curve`). Mie needs `MIEPYTHON_USE_JIT=1`
  (set by `dust.py`), else it takes a minute. The old single-temperature `fit_disk` kinds remain for comparison but are
  not run.
- **Disk mass** (`dust.disk_masses_mearth`, 2026-12-13; columns `disk_mass_mearth` with `_err_lo` / `_err_hi` on `sed_fits` and
  `disks`, migration 0009): artefact's `RTModel.calculate_disc_mass` extends the fitted dust to 200 km planetesimals
  (Krivov & Wyatt 2021, Eq. 9; dust to 1 mm, slope 3.7 to 1 km, 2.8 beyond). Errors come from the same draws of dust mass, q
  and a_min as the dust mass errors. **No disk mass where the fitted q is -4 or steeper** (the law stops there; the fit's
  message says so; a draw beyond -4 counts as 0 in the errors), and none for the modified blackbody (no size distribution).
  It is very sensitive to q. Every dust-model row has one (inner belts too); the `sed_fit` disk row and the sample page's
  `disk_mass_mearth` take the resolved-radius main belt only, never the assumed radius.
- **Photometry used**: a catalog flux is dropped where a paper gives its own detection in the same filter (two bands are
  the same filter when `config/filters.yaml` maps them to one; `fit.drop_where_a_paper_measured_the_band`): the catalogs'
  point-source Herschel and MIPS fluxes are too low for a resolved disk (HD 10647: SPIRE 250 0.25 Jy against 0.312 Jy
  for the whole disk), and a paper's upper limit never replaces a detection. Magnitudes without an error (saturated) are dropped; all IRAS points are dropped (kept in the data and on the plots,
  superseded by WISE, Spitzer, AKARI and Herschel; decided 2026-11-17), and so are all Pan-STARRS1 points (also kept and
  plotted; it saturates on bright stars and then quotes tiny errors on fluxes several times too low, which pinned
  HD 140775, HD 151613 and HD 281691 at a grid edge; decided 2026-12-10; all stars refitted the same day: 1,078 ok, 17 too few points, 4 no distance, and stars with
  Pan-STARRS data fitted with chi2/dof above 10 fell from 320 to 38);
  a flux without an error counts as 20% uncertain.
- **Limit beside a measurement** (`fit.drop_limits_where_the_band_was_measured`, 2026-12-12): an upper limit is left out
  of the fit when the same filter has a detection, from any source (Chen+2014 flags a 15 mJy limit at 70 micron for
  HD 110058, which has a 337 mJy measurement).
  So is a limit below a detection at nearly the same wavelength (within 5%) in another filter (decided 2026-12-13:
  HD 53143, an 83 mJy MIPS 70 limit beside 195 mJy from PACS); a limit above the detection stays. 9 stars refitted.
- The fit reads only the database. `get_or_fetch_star` / `refresh_star` fill it from the catalogs and then apply
  the curated files (`config/papers/*.csv`, SONS tables) via `ingest/stored_sources.py`, so no separate load is needed.
  A new paper CSV is picked up on the next refresh of each star it mentions.
  REASONS is stored in `config/reasons_table.csv` (written from the survey pickle by `scripts/export_reasons.py`);
  its star-only ALMA flux (`ALMA.star`) is kept in the database but not fitted.
- **Colour corrections** (`sed/colour.py`, tables in `config/colour_corrections.yaml`, each with its source and whether
  to divide or multiply): WISE, AKARI, Spitzer IRAC and MIPS, IRAS, Herschel PACS and SPIRE catalog bands. The factor
  comes from the slope of a first-pass fit at the band (black-body tables where the slope is inside their range, else
  power-law tables); `fit_star_sed` fits once, corrects, fits again. Rule: fluxes from papers are assumed already colour corrected, fluxes from catalogs are not (`sources` in the YAML,
  with `overrides` such as Chen+2014 MIPS).
  PACS/SPIRE catalog fluxes are uncorrected (confirmed); Chen+2014 MIPS fluxes are already corrected.
- **Filters** (`avalanchedb/filters/`, `config/filters.yaml`, curves in `config/filters/`, committed): a band with a filter
  is compared with the model integrated over the filter, for the reference spectrum its catalog assumes (`index`:
  F_nu ~ nu^-index; WISE 2, IRAS/AKARI/IRAC/PACS/SPIRE 1, MIPS a 10000 K blackbody, others flat). This is the colour
  correction done exactly: catalog fluxes and every flat-reference band (2MASS, Gaia, ALMA, SCUBA-2, IRS) are
  integrated whatever their source; paper fluxes in other bands are taken as already corrected and compared at the
  band's wavelength. `Photometer.evaluate(model)` calls the model once for all bands (weights are a dot product).
  Bands that are a flat flux density at one wavelength (the binned IRS points, ATCA and VLA) are listed `monochromatic: true`
  in `config/filters.yaml` and need no filter. A band with no filter is fitted at its wavelength with the old colour tables, and reported: `SedReport.warnings`,
  `stellar_fits.message`, `filter_warnings` in `/star/{name}`, a notice on the star page, and
  `python -m avalanchedb.filters missing` (AVALANCHEDB_DB picks the file). Filters come from SVO (`scripts/fetch_filters.py`
  reads config/filters.yaml and downloads what is missing) or are built: ALMA bands from their standard windows
  and `ALMA/ALMA.B6.REASONS` from the REASONS correlator setup (Matra et al. 2025); Spitzer IRS 13/31 are top hats
  over 8.5-13 and 30-34 micron (Chen+2014). pyphot (optional) only cross-checks and exports: `pyphot_filter`
  (pyphot 2.1 needs a stand-in for `fcntl` on Windows). Magnitudes are still converted to Jy at ingest.
- **Second component**: the free fit may add a warmer blackbody (`sed_fits` row with component `warm`), kept only if
  the BIC improves by 10 and it is at least 1.3x the cold temperature. The dust-model fits use the inner belt
  above instead. For HD 10647 a single belt was 5 sigma short at 24 micron; the inner belt (about 350 K, 0.7 au, near the
  smallest radius allowed) cuts chi2 from 154 to 66, so it is as much a warm-dust component as a distinct belt.
- Decisions 2026-11-17: the 3 mm largest grain stays (`dust.mass_for_largest_grain` scales the mass to another size from the
  fitted q and a_min); the HD 10647 mm excess is probably a background galaxy in low-resolution data and is left; belt-radius
  errors are not propagated (typically small); composition / porosity fitting, scattered light and image modelling are future
  GitHub requests; fluxes (Jy) are the uniform unit where possible; more IRS spectra wait on the Spitzer Heritage Archive.
  The star page has a "Download JSON" button (`app.star_json`: the record and the SED curves).
- tau Ceti: `config/papers/2014MNRAS.444.2665L.csv` (Lawler+2014, arXiv 1408.2791) gives a Herschel-resolved extended belt:
  inner edge 2-3 au (1-10 acceptable), outer 55 +- 5 au, stored as radius 29 +- 5 au and width 52 +- 7 au (mid-point and
  difference of the edges), inclination 35 +- 10 deg, PA 105 +- 10 deg. The resolved-radius fit now uses it. Its Herschel
  fluxes (Table 2) are not loaded: it is unclear whether they are star-subtracted. Not yet refitted: the VizieR mirrors were down
  on 2026-11-17, so tau Ceti's a_min with this belt is unchecked.
- Gaia DR2 (`gaia_dr2`, VizieR I/345/gaia2, parallax only) is verified and fetched since 2026-12-11. Stars stored before
  then have no DR2 row until they are refreshed.
- Not done: catalogues for a core database of debris discs.
- To do (PROJECT_CONTEXT.md, "Future action items"): the PHOENIX grid is limited to 3000-12000 K and log g 3.5-4.5; 96 stars at 12000 K have
  unreliable PHOENIX fits that still read "ok". BT-NextGen (above) removes the hot limit; the 3000 K floor and the choice of default remain.

## Conventions
- ruff (lint + format, line length 110), full type hints, docstrings on public functions.
- Clear names that a non-expert can read. Avoid clever one-liners.
- Network calls go only through `avalanchedb.ingest`. Tests must mock them.
- Each milestone ships with tests and a git commit.
