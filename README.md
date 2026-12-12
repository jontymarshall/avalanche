# Avalanche

A database of stars and their circumstellar (mainly debris) disks, with a web dashboard and an API. The data are
assembled from SIMBAD, VizieR, the ESA Gaia archive and literature tables, and stored in PostgreSQL. Avalanche fits
each star's spectral energy distribution (SED) itself, so stellar and disk parameters come from one consistent
analysis rather than from a mixture of papers.

**Names.** The project is Avalanche. Its Python package, commands, environment variables and database are
called `avalanchedb` (`import avalanchedb`, `python -m avalanchedb.serve`, `AVALANCHEDB_...`), and the repository is `avalanche`.

## Contents

- [What it does](#what-it-does)
- [Installation](#installation)
- [Usage](#usage)
- [Accounts and roles](#accounts-and-roles)
- [The database](#the-database)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [Repository structure](#repository-structure)
- [Tests and development](#tests-and-development)
- [Limitations](#limitations)

## What it does

Built for a research group (fewer than 100,000 stars) running it on one machine or one shared server.

- **Look up a star** by any name. Known stars come from the database. Unknown ones are fetched: SIMBAD resolves
  the name, then every verified catalog in `config/catalogs.yaml` is queried at the star's position for the
  catalog's epoch. Results are stored with their provenance (catalog, bibcode, time fetched, how the match was made).
- **Adopted values.** Parallax comes from Gaia DR3, else Hipparcos, else Gaia DR2; proper motions from Gaia DR3.
  Uncertainties are asymmetric (`_err_lo`, `_err_hi`).
- **Fit the star** with BT-NextGen models (PHOENIX-ACES is selectable): Teff, radius, luminosity, log g and [Fe/H].
  Mass and age come from Gaia FLAME, else MIST isochrones.
- **Fit the disk** to the excess above the star in three ways: a modified blackbody, and a dust model with an
  assumed or a resolved belt radius. The dust model uses the
  [artefact](https://github.com/jontymarshall/artefact) radiative transfer code (Mie absorption, grain
  temperatures) for the dust mass, size exponent q and smallest grain size, with an optional inner belt. Photometry
  is compared with the model integrated over each band's filter. The dust model's mass is also extrapolated to a
  total disk mass, up to 200 km planetesimals, with the size law of Krivov & Wyatt (2021).
- **Ingest literature.** Curated CSV files per paper (`config/papers/`), the REASONS and SONS surveys and binned
  Spitzer IRS spectra are applied on every refresh. A paper with no CSV yet can be read by Claude Code into an
  unreviewed one.
- **Surveys.** Named samples (REASONS, SONS, DEBRIS, DUNES and others, in `config/surveys.yaml`) that visitors can
  open and administrators can extend.
- **Explore** in a dashboard: a single-star page (parameters, SED plot, catalog queries, photometry) and a sample
  page (surveys, filters, table, scatter plot, histogram, downloads). A FastAPI backend serves the same data to
  scripts.
- **Run at scale.** Fetching, fitting and ingesting run as background jobs with rate limits per service, optionally
  in separate worker processes.

Not included: a sky viewer, an HR diagram, scattered-light modelling, or per-star quality flags.

## Installation

**Requirements:** Python 3.12, [uv](https://docs.astral.sh/uv/), `git` (the dust model is installed from GitHub),
and [Docker](https://docs.docker.com/get-docker/) for PostgreSQL (or a PostgreSQL server of your own).

```bash
git clone https://github.com/jontymarshall/avalanche.git
cd avalanche
uv sync
uv run pytest        # offline; checks the installation
```

The model grids are committed in `config/`, so no model files have to be downloaded to run fits.

### Set up PostgreSQL

With Docker running and the app stopped:

```bash
uv run python -c "from avalanchedb.db import init_db, make_engine; init_db(make_engine())"
uv run python scripts/switch_to_postgres.py
```

The first command makes an empty SQLite file, `data/avalanchedb.sqlite`, which the second needs as its starting point
(skip it if you already have one, and its contents are copied over). The script then:

1. puts a random database password in `.env`;
2. starts PostgreSQL in Docker, published on this machine only (port 5432);
3. creates the tables and copies the SQLite data, checking the row counts;
4. writes the database address to `data/database.url`, which the app and scripts use from then on;
5. starts a daily backup into `./backups`.

`.env` and `data/` are not committed. Both `.env` and `data/database.url` hold the password.

To use an existing PostgreSQL server instead, set `DATABASE_URL=postgresql://user:password@host/avalanchedb` and create
the tables with `uv run python -m avalanchedb.migrate upgrade`.

**Without PostgreSQL.** With no `DATABASE_URL` and no `data/database.url`, the app uses the SQLite file. That is
enough to try it, but SQLite allows one writer at a time, so jobs run one at a time.

### Network access

Fetching needs SIMBAD, VizieR and the ESA Gaia archive. The Harvard mirrors of SIMBAD and VizieR are the defaults.
To use the CDS servers in Strasbourg, or other mirrors, set the variables under [Configuration](#configuration).

## Usage

### Start the dashboard and API

```bash
uv run python -m avalanchedb.serve
```

| Address | What |
|---|---|
| http://127.0.0.1:8050/?star=HD%2010647 | single-star page |
| http://127.0.0.1:8050/sample | sample page: surveys, names, filters, table, scatter plot, histogram, downloads |
| http://127.0.0.1:8050/admin | administration: batch jobs, ingest a paper or catalog, surveys |
| http://127.0.0.1:8050/login | sign in |
| http://127.0.0.1:8000/docs | API documentation |

Restart the app after updating the code.

- **Single-star page.** An unknown star offers **Fetch from catalogs**; a stored one offers **Refresh catalogs** and
  **Re-fit SED**. SIMBAD only matches registered identifiers: `HD 10647` works, `q1 Eri` does not (SIMBAD calls it
  `* q01 Eri`).
- **Sample page.** Choose a survey, paste a list of names, or filter on any column. In plots of the grain size
  exponent q or the smallest grain size, stars fitted with a resolved belt radius are drawn filled and those with an
  assumed radius hollow. Clicking a point opens the star.
- **Administration page.** Queue a fetch, refresh or re-fit for many stars, apply a catalog or paper to them, and
  make surveys and add stars to them.

### Use the API

```bash
curl "http://127.0.0.1:8000/stars?min_distance_pc=5&max_distance_pc=30&sort=distance_pc&limit=20"
curl "http://127.0.0.1:8000/stars?survey=REASONS"
curl "http://127.0.0.1:8000/star/HD%2010647"
curl -X POST http://127.0.0.1:8000/jobs -H "content-type: application/json" \
     -d '{"action": "fetch", "name": "HD 10647"}'
```

Filters on `/stars` are `min_<column>`, `max_<column>`, `has_<column>=true`, `<column>=value`, `q=<name part>`,
`survey`, `names`, `sort`, `desc`, `limit`, `offset` and `columns=a,b`. `/stars/columns` lists the columns,
`/stars/points` returns every match as one list per column and `/stars.csv` returns a CSV file. Job actions are
`fetch`, `refresh` and `fit`; a GET never starts a job. Once accounts exist, send a token (see
[Accounts and roles](#accounts-and-roles)) with anything beyond what a guest may do.

### Use it from Python

```python
from avalanchedb.db import database_url, init_db, make_engine, make_session_factory
from avalanchedb.sed.fit import fit_star_sed
from avalanchedb.services import get_or_fetch_star

engine = make_engine(database_url())  # without database_url(), make_engine() always opens the SQLite file
init_db(engine)
Session = make_session_factory(engine)

with Session() as session:
    star = get_or_fetch_star(session, "HD 10647")  # SIMBAD + catalogs, stored with provenance
    report = fit_star_sed(session, star)  # star fit, then the three disk fits
    session.commit()
    print(report.stellar_status, report.disk_status)
```

### Add many stars

```bash
uv run python scripts/import_star_list.py my_stars.csv     # names in the first column; safe to rerun
uv run python scripts/fit_stars.py                          # fit any stored star that has no fit
```

A new star takes about 40 seconds to fetch and fit. A report is written to `data/import_<file>.csv`.

### Add literature data

Each paper is one reviewed CSV in `config/papers/<bibcode>.csv` (the columns are described at the top of
`src/avalanchedb/ingest/papers.py`). Commit it, then refresh the stars it mentions, or apply it from the Administration
page. Only numbers and citations are stored. Values the code derives itself (T_dust, R_bb, f_d, dust mass, disk mass,
stellar parameters) are not taken from papers.

A paper with no CSV is downloaded from arXiv (found through NASA ADS, so set `ADS_API_TOKEN`) and read by Claude
Code, which must be installed and signed in. The result goes to `data/papers/` marked as unreviewed: check it, then
move it to `config/papers/`. A Claude Free, Pro or Max sign-in may only be used for your own reading; a service that
others use needs an API key (`AVALANCHEDB_CLAUDE_USE_API_KEY=1`).

### Command-line tools

| Command (`uv run ...`) | Purpose |
|---|---|
| `python -m avalanchedb.serve` | start the API and dashboard |
| `python -m avalanchedb.auth add-user <name> <user\|admin>` | make an account (also `set-password`, `set-role`, `disable-user`, `list-users`, `new <name>`) |
| `python -m avalanchedb.migrate upgrade` | bring a PostgreSQL database up to date (also `check`, `stamp`) |
| `python -m avalanchedb.worker` | run queued jobs in a separate process |
| `python -m avalanchedb.filters missing` | list photometry bands with no filter curve |
| `python scripts/import_star_list.py <file.csv>` | add a list of stars |
| `python scripts/fit_stars.py [--all]` | fit stored stars |
| `python scripts/fetch_filters.py` | download the filters named in `config/filters.yaml` from SVO |
| `python scripts/verify_catalogs.py` | check `config/catalogs.yaml` against live VizieR |
| `python scripts/export_irs_spectrum.py "HD 10647"` | bin a star's Spitzer IRS spectrum into a paper CSV |

## Accounts and roles

| Role | May |
|---|---|
| guest (not signed in) | look up single stars and open the predefined surveys |
| user | also filter freely, paste lists of names and download results |
| admin | also fetch, refresh, re-fit, ingest and manage surveys |

With no accounts and no API tokens, everyone is an administrator, which suits a laptop. To require sign-in, make
accounts and set a key that signs the sessions. In PowerShell:

```powershell
$env:AVALANCHEDB_SECRET_KEY = "<a long random string>"
uv run python -m avalanchedb.auth add-user ana user
uv run python -m avalanchedb.auth add-user root admin
```

(In a Unix shell, `export AVALANCHEDB_SECRET_KEY="..."`.) Keep the key the same across restarts. Passwords need 10 or
more characters and are stored as salted scrypt hashes. A sign-in lasts 12 hours.

Programs sign in with `POST /auth/login`, or use an API token: `python -m avalanchedb.auth new <name>` prints one, with
the `name:sha256` entry to put in `AVALANCHEDB_API_TOKENS`. Every API token is an administrator. Both are sent as
`Authorization: Bearer <token>`.

The app serves plain HTTP. Put a TLS proxy in front of any copy that others can reach (`deploy/` has one, see
[Deployment](#deployment)). `avalanchedb.serve` refuses to
listen beyond this machine with no accounts and no tokens unless `AVALANCHEDB_ALLOW_OPEN=1`.

## The database

**Which database is used**, in order: `DATABASE_URL`; else the SQLite file named by `AVALANCHEDB_DB`; else the address in
`data/database.url`; else `data/avalanchedb.sqlite`. After switching to PostgreSQL the SQLite file is no longer updated.
Deleting `data/database.url` goes back to it, without the changes made since.

**Schema changes** to PostgreSQL are made only by migrations: run `uv run python -m avalanchedb.migrate upgrade` after
updating the code. The API will not start on a database that is not up to date.

**Backups.** The `backup` service writes a dump to `./backups` every day and keeps 14 days. Copy them off the
machine. To restore one into a new database:

```bash
docker compose --profile postgres cp backups/<file>.dump db:/tmp/restore.dump
docker compose --profile postgres exec db createdb -U avalanchedb restored
docker compose --profile postgres exec db pg_restore -U avalanchedb --no-owner -d restored /tmp/restore.dump
```

Then point `data/database.url` (or `DATABASE_URL`) at `restored`.

**Roles.** `scripts/postgres_roles.sql` creates a read-write role and a read-only one; set the read-only address as
`DATABASE_URL_READONLY` so that requests cannot change data.

## Configuration

Set through environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | from `data/database.url` | PostgreSQL address |
| `DATABASE_URL_READONLY` | unset | PostgreSQL role that cannot write, used for requests |
| `AVALANCHEDB_DB` | `data/avalanchedb.sqlite` | SQLite file, used when `DATABASE_URL` is unset |
| `AVALANCHEDB_DB_POOL` | 10 | PostgreSQL connections kept open |
| `AVALANCHEDB_API_URL` | `http://127.0.0.1:8000` | where the dashboard finds the API |
| `AVALANCHEDB_HOST`, `AVALANCHEDB_API_PORT`, `AVALANCHEDB_DASH_PORT` | `127.0.0.1`, 8000, 8050 | listen address and ports |
| `AVALANCHEDB_SECRET_KEY`, `AVALANCHEDB_API_TOKENS`, `AVALANCHEDB_ALLOW_OPEN` | unset | sign-in (see above) |
| `AVALANCHEDB_PUBLIC` | unset | `1`: a copy on the internet behind an HTTPS proxy (stricter start-up, cookies, limits) |
| `AVALANCHEDB_RATE_LIMIT` | 600 | requests a minute from one address, in public mode (0: no limit) |
| `AVALANCHEDB_JOBS` | `inline` | `external`: the API only queues jobs and `avalanchedb.worker` runs them |
| `AVALANCHEDB_JOB_WORKERS` | 2 (1 on SQLite) | jobs run at once |
| `AVALANCHEDB_FETCH_WORKERS` | 6 | catalogs queried at once for one star |
| `AVALANCHEDB_CACHE_DAYS` | 30 | a batch refresh keeps catalogs fetched this recently |
| `AVALANCHEDB_MODEL_GRID` | `btnextgen` | stellar models (`phoenix` for PHOENIX-ACES) |
| `AVALANCHEDB_SIMBAD_SERVER` | `simbad.harvard.edu` | SIMBAD server (CDS: `simbad.cds.unistra.fr`) |
| `AVALANCHEDB_VIZIER_SERVER`, `AVALANCHEDB_VIZIER_SCHEME` | `vizier.cfa.harvard.edu`, `https` | VizieR servers (comma-separated, tried in turn) |
| `AVALANCHEDB_RATE_SIMBAD`, `AVALANCHEDB_RATE_VIZIER`, `AVALANCHEDB_RATE_TAP` | see `CLAUDE.md` | `"<min interval s>,<max concurrent>"` |
| `ADS_API_TOKEN` | unset | NASA ADS, for downloading paper PDFs |
| `AVALANCHEDB_CLAUDE_MODEL`, `AVALANCHEDB_CLAUDE_BIN`, `AVALANCHEDB_CLAUDE_TIMEOUT` | see `CLAUDE.md` | reading papers with Claude Code |

Catalogs, columns and units are defined in `config/catalogs.yaml`; new catalogs are added there, not in code.

## Deployment

`docker compose up --build` runs the API (:8000) and dashboard (:8050) in a container, published on 127.0.0.1 only.
The image runs as an unprivileged user with a read-only filesystem; only `./data` (or `AVALANCHEDB_DATA_DIR`) is written.
Add a separate worker with `AVALANCHEDB_JOBS=external docker compose --profile worker up -d`.

**With PostgreSQL**, the container needs its own address for the database, because `data/database.url` points at
`127.0.0.1`, which inside a container is the container itself. Put
`DATABASE_URL=postgresql://avalanchedb:<password>@db/avalanchedb` in `.env` (the password is the `POSTGRES_PASSWORD` there),
then run `docker compose --profile postgres up -d`. The full steps are at the top of `docker-compose.yml`.

**On a public web server**, use `deploy/docker-compose.yml` instead: it adds an HTTPS proxy, a worker, database roles,
backups and the public-mode protections. Hosting advice, costs, steps and the known security gaps are in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Repository structure

```
src/avalanchedb/
  models.py        database schema (stars, catalog queries, photometry, disks, fits, surveys, users, jobs)
  db.py            engine and sessions; the wide table behind the sample page
  catalogs.py      reads config/catalogs.yaml
  services.py      get_or_fetch_star(), refresh_star(), adopted astrometry, filtered queries
  surveys.py       named samples of stars
  ingest/          SIMBAD, VizieR and TAP fetching, rate limits, paper / survey / IRS loaders, star lists
  filters/         filter library, band-to-filter mapping, SVO download, ALMA filters
  sed/             model grids, stellar fit, disk fits, dust model, colour corrections, plot curves
  api.py           FastAPI application
  jobs.py, work.py, worker.py   background jobs
  auth.py          accounts, sessions and API tokens
  migrate.py       Alembic migrations for PostgreSQL
  serve.py         starts the API and dashboard together
  dashboard/       Dash application (reads only through the API)
config/            catalogs, surveys, filters, colour corrections, model grids, optical constants, paper CSVs
migrations/        Alembic migration scripts
deploy/            public server: HTTPS proxy, app, worker, database, backup
docs/              deployment guide
scripts/           imports, fitting, catalog checks, filter download, PostgreSQL setup, roles and backup
tests/             pytest suite (offline: the network is mocked)
Dockerfile, docker-compose.yml
CLAUDE.md          detailed technical notes: data model, SED-fitting method, conventions
PROJECT_CONTEXT.md decision log
```

`data/` (not committed) holds the database address, any SQLite file, import reports and unreviewed paper CSVs.

## Tests and development

```bash
uv run pytest                # about 500 tests; offline, the network is mocked
uv run ruff check --fix .    # lint
uv run ruff format .         # format (line length 110)
```

`tests/test_postgres.py` runs against a real server only when `AVALANCHEDB_TEST_POSTGRES_URL` names a scratch database.

A change to `models.py` needs a migration: `uv run alembic revision --autogenerate -m "what changed"` against a
database at the previous revision, then review and commit the file. A test fails if models and migrations differ.

To update the dust model code: `uv lock --upgrade-package artefact`, then run the tests.

Conventions: type hints and docstrings on public functions, readable names, network calls only through
`avalanchedb.ingest`, and each feature with tests and a commit.

## Limitations

- A star cooler than the model grid (3000 K) that fits badly gets no disk values. Some faint cool stars that fit
  moderately well still show impossible fractional luminosities (above 1), so check before using them.
- In a few two-temperature blackbody fits, the component shown as the disk holds much less of the light than the
  warm one.
- The largest grain size is fixed at 3 mm, and the dust mass depends on it (1 mm gives about 20% less, 10 mm about
  40% more for HD 10647). Grains are astronomical silicate only.
- Where the data say little about q or the smallest grain size, the fitted value stays near its starting assumption
  (for q, −3.5).
- Scattered light is not modelled.
- A main-sequence star's age from temperature and luminosity alone is loose, so read its errors.
- IRS spectra are included for HD 10647 only so far.
- Jobs cannot be cancelled, and a job interrupted by a restart is marked failed rather than retried.
- No licence file has been added yet.
