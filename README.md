# dust_cloud (stardb)

A local database of stars and their circumstellar (mainly debris) disks, with a web dashboard and an API.
The data are assembled from SIMBAD, VizieR, the ESA Gaia archive and curated literature tables. The code fits
each star's spectral energy distribution (SED) itself, so stellar and disk parameters come from one consistent
analysis rather than from a mixture of papers.

The Python package is called `stardb`; the repository is `dust_cloud`.

## Contents

- [What it does](#what-it-does)
- [Repository structure](#repository-structure)
- [Installation](#installation)
- [Usage](#usage)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [Tests and development](#tests-and-development)
- [Limitations](#limitations)

## What it does

**Scope.** Built for a research group (fewer than 100,000 stars) running it locally or on one shared server.

- **Look up a star** by any name. Known stars come from the database. Unknown ones are fetched: SIMBAD resolves
  the name, then every catalog in `config/catalogs.yaml` is queried at the star's epoch-corrected position, and
  the results are stored with their provenance (catalog, bibcode, time fetched, how the match was made).
- **Adopted values.** Parallax and distance come from Gaia DR3 (else Hipparcos), proper motions from Gaia DR3.
  Uncertainties are asymmetric (`_err_lo`, `_err_hi`).
- **Fit the SED** (`stardb/sed/`). The star is fitted with PHOENIX-ACES models (Teff, radius, luminosity, log g,
  [Fe/H], mass). The disk is then fitted to the excess in three ways: a free modified blackbody, a dust model with
  an assumed belt radius, and a dust model at the resolved belt radius. The dust model uses the
  [artefact](https://github.com/jontymarshall/artefact) radiative transfer code (Mie absorption, grain
  temperatures) to fit the dust mass, size exponent q and smallest grain size, with an optional inner belt.
  Photometry is compared with the model integrated over each band's filter response (SVO, ALMA and Spitzer
  filters are in `config/filters/`). Catalog fluxes are colour corrected; paper fluxes are taken as already corrected.
- **Ingest literature.** Curated CSV files per paper (`config/papers/`), the REASONS and SONS surveys, and binned
  Spitzer IRS spectra are applied on every refresh.
- **Explore.** A Plotly Dash dashboard has a single-star page (parameters, SED plot, catalog queries, photometry)
  and a group page (filters on any column, table, scatter plot, histogram, CSV export, batch jobs). A FastAPI
  backend serves the same data to scripts.
- **Run at scale.** Fetching, refreshing and fitting run as background jobs with rate limits per service,
  optionally in a separate worker process. Optional bearer-token login protects the job endpoints.

Not included: a sky viewer, an HR diagram, scattered-light modelling, or per-star quality flags.

## Repository structure

```
src/stardb/
  models.py        database schema (stars, aliases, catalog_fetches, measurements, photometry, disks,
                   disk_observations, stellar_fits, sed_fits, jobs)
  db.py            engine and sessions (SQLite or PostgreSQL); the wide table behind the group view
  catalogs.py      reads config/catalogs.yaml
  services.py      get_or_fetch_star(), refresh_star(), adopted astrometry, filtered queries
  ingest/          SIMBAD resolver, VizieR and TAP fetching, rate limits, paper / REASONS / SONS / IRS loaders
  filters/         filter library, band-to-filter mapping, SVO download, ALMA spectral-window filters
  sed/             PHOENIX grid, stellar fit, disk fits, artefact dust model, colour corrections, plot curves
  api.py           FastAPI application
  jobs.py, work.py, worker.py   background jobs: queue, what each job does, the optional worker process
  auth.py          API tokens
  migrate.py       Alembic migrations for PostgreSQL
  serve.py         starts the API and the dashboard together
  dashboard/       Dash application (reads only through the API)
config/            catalogs.yaml, filters.yaml, colour_corrections.yaml, filter curves, optical constants,
                   curated paper CSVs, survey tables, the binned PHOENIX grid (2.4 MB)
migrations/        Alembic migration scripts
scripts/           catalog verification, filter download, survey / IRS export, PostgreSQL copy, roles and backup
tests/             pytest suite (offline: the network is mocked)
Dockerfile, docker-compose.yml
CLAUDE.md          detailed technical notes and conventions
PROJECT_CONTEXT.md decision log
```

`data/` (not committed) holds the SQLite database and the optional raw PHOENIX model files.

## Installation

**Requirements:** Python 3.12, [uv](https://docs.astral.sh/uv/), and `git` (the dust model, artefact, is installed
from GitHub).

```bash
git clone https://github.com/jontymarshall/dust_cloud.git
cd dust_cloud
uv sync
```

`uv sync` installs the locked dependencies into `.venv` (including lmfit 1.3.4 and artefact 0.1.0). The binned
PHOENIX grid is already in `config/phoenix_grid.npz`, so the 3.5 GB of PHOENIX model files are not needed to run
fits. Two optional tools are extras: `uv sync --extra papers` (reading paper PDFs) and `uv sync --extra filters`
(cross-checking the filter library with pyphot).

Check the installation:

```bash
uv run pytest
```

**Network access.** Fetching needs SIMBAD, VizieR and the ESA Gaia archive. The Harvard mirrors of SIMBAD and VizieR
are the defaults. To use the CDS servers in Strasbourg, or other mirrors, set (see [Configuration](#configuration)):

```bash
export STARDB_SIMBAD_SERVER=simbad.harvard.edu
export STARDB_VIZIER_SERVER=vizier.nao.ac.jp,vizier.china-vo.org
export STARDB_VIZIER_SCHEME=http
```

## Usage

### Start the dashboard and API

```bash
uv run python -m stardb.serve
```

| Address | What |
|---|---|
| http://127.0.0.1:8050/?star=HD%2010647 | single-star page |
| http://127.0.0.1:8050/group | group page: filters, table, scatter, histogram, CSV export, batch jobs |
| http://127.0.0.1:8000/docs | API documentation |

On the star page, an unknown star offers **Fetch from catalogs**; a stored one offers **Refresh catalogs** and **Re-fit SED**.
On the group page, **Batch jobs** queues a fetch, refresh or re-fit for pasted names or for the stars the
current filters match, and shows a live job table.

SIMBAD only matches registered identifiers: `HD 10647` works, `q1 Eri` does not (SIMBAD calls it `* q01 Eri`).

### Use the API

```bash
curl "http://127.0.0.1:8000/stars?min_distance_pc=5&max_distance_pc=30&sort=distance_pc&limit=20"
curl "http://127.0.0.1:8000/star/HD%2010647"
curl -X POST http://127.0.0.1:8000/jobs -H "content-type: application/json" \
     -d '{"action": "fetch", "name": "HD 10647"}'
```

Filters on `/stars` are `min_<column>`, `max_<column>`, `has_<column>=true`, `<column>=value`, `q=<name part>`,
`sort`, `desc`, `limit`, `offset` and `columns=a,b`. `/stars/columns` lists the columns, `/stars/points` returns
every match as one list per column, and `/stars.csv` returns a CSV file. Job actions are `fetch`, `refresh` and
`fit`; a GET never starts a job.

### Use it from Python

```python
from stardb.db import init_db, make_engine, make_session_factory
from stardb.sed.fit import fit_star_sed
from stardb.services import get_or_fetch_star

engine = make_engine()  # data/stardb.sqlite, or STARDB_DB / DATABASE_URL
init_db(engine)
Session = make_session_factory(engine)

with Session() as session:
    star = get_or_fetch_star(session, "HD 10647")  # SIMBAD + catalogs, stored with provenance
    report = fit_star_sed(session, star)  # star fit, then the three disk fits
    session.commit()
    print(report.stellar_status, report.disk_status)
```

### Add literature data

Each paper is one reviewed CSV in `config/papers/<bibcode>.csv` (schema at the top of
`src/stardb/ingest/papers.py`). Commit it, then refresh the stars it mentions. Only numbers and citations are
stored. Values the code derives itself (T_dust, R_bb, f_d, dust mass, stellar parameters) are not taken from papers.

```python
from stardb.ingest.papers import get_data_from_pdf

get_data_from_pdf(session, ["HD 10647"], "2021MNRAS.506.1978L")
```

With no CSV present, the call fetches the paper (ADS token in `ADS_API_TOKEN`, then arXiv, or pass `pdf_path`) and
reports the pages that mention each object, so the CSV can be written.

### Command-line tools

| Command | Purpose |
|---|---|
| `uv run python -m stardb.filters missing` | photometry bands that have no filter curve (fitted at one wavelength instead) |
| `uv run python scripts/fetch_filters.py` | download the filters named in `config/filters.yaml` from SVO |
| `uv run python scripts/verify_catalogs.py` | check `config/catalogs.yaml` against live VizieR |
| `uv run python scripts/export_irs_spectrum.py "HD 10647"` | bin a star's Spitzer IRS spectrum into a paper CSV |
| `uv run python -m stardb.auth add-user <name> <user\|admin>` | make an account (also `new <name>`: an API token) |
| `uv run python -m stardb.migrate upgrade` | migrate a PostgreSQL database |
| `uv run python -m stardb.worker` | run queued jobs in a separate process |

### Accounts and roles

Visitors are **guests** (no sign-in: look up single stars, and open the predefined surveys on the sample page),
**users** (also free filters, a list of names, batch queries of stored stars and downloads) or **administrators**
(also fetch, refresh, re-fit and ingest, and the Administration page). With no accounts the dashboard is open and
everyone is an administrator, which suits a laptop. To set up sign-in, make accounts and a key for the cookies:

```bash
export STARDB_SECRET_KEY="<a long random string>"             # signs sessions; keep it the same across restarts
uv run python -m stardb.auth add-user ana user                # asks for the password (10 characters or more)
uv run python -m stardb.auth add-user root admin
uv run python -m stardb.auth list-users                       # also: set-password, set-role, disable-user
```

Passwords are kept as salted scrypt hashes. The dashboard's `/login` page signs a visitor in (12-hour session in
their own cookie); programs use `POST /auth/login` or an API token (`python -m stardb.auth new <name>`, set as a
`name:sha256` entry in `STARDB_API_TOKENS`; every API token is an administrator) and send
`Authorization: Bearer <token>`. `stardb.serve` refuses to listen beyond this machine with no accounts and no
tokens unless `STARDB_ALLOW_OPEN=1`. Put TLS in front of any dashboard that others can reach.

## Configuration

Set through environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `STARDB_DB` | `data/stardb.sqlite` | SQLite file |
| `DATABASE_URL` | unset | PostgreSQL URL (wins over `STARDB_DB`) |
| `DATABASE_URL_READONLY` | unset | PostgreSQL role that cannot write, used for requests |
| `STARDB_API_URL` | `http://127.0.0.1:8000` | where the dashboard finds the API |
| `STARDB_HOST`, `STARDB_API_PORT`, `STARDB_DASH_PORT` | `127.0.0.1`, 8000, 8050 | listen address and ports |
| `STARDB_SECRET_KEY`, `STARDB_API_TOKENS`, `STARDB_ALLOW_OPEN` | unset | sign-in (see above) |
| `STARDB_JOBS` | `inline` | `external`: the API only queues jobs and `stardb.worker` runs them |
| `STARDB_JOB_WORKERS` | 2 | jobs run at once |
| `STARDB_FETCH_WORKERS` | 6 | catalogs queried at once for one star |
| `STARDB_CACHE_DAYS` | 30 | batch refresh keeps catalogs fetched this recently |
| `STARDB_SIMBAD_SERVER` | `simbad.harvard.edu` | SIMBAD server (CDS: `simbad.cds.unistra.fr`) |
| `STARDB_VIZIER_SERVER`, `STARDB_VIZIER_SCHEME` | `vizier.cfa.harvard.edu`, `https` | VizieR servers (comma-separated, tried in turn) |
| `STARDB_RATE_SIMBAD`, `STARDB_RATE_VIZIER`, `STARDB_RATE_TAP` | see `CLAUDE.md` | `"<min interval s>,<max concurrent>"` |
| `ADS_API_TOKEN` | unset | NASA ADS, for downloading paper PDFs |

Catalogs, columns and units are defined in `config/catalogs.yaml`; new catalogs are added there, not in code.

## Deployment

**Docker.**

```bash
docker compose up --build              # API on :8000 and dashboard on :8050, bound to 127.0.0.1
```

The image is built in two stages and runs as an unprivileged user with a read-only filesystem. The database is
mounted from `./data` (or `STARDB_DATA_DIR`). Add a separate worker with
`STARDB_JOBS=external docker compose --profile worker up -d`.

**PostgreSQL.** Set `DATABASE_URL`, then:

```bash
uv run python -m stardb.migrate upgrade
uv run python scripts/sqlite_to_postgres.py data/stardb.sqlite    # optional: copy an existing SQLite database
```

`scripts/postgres_roles.sql` creates a read-write and a read-only role, and `scripts/backup_postgres.sh` takes
a `pg_dump`. `docker compose --profile postgres up -d` starts PostgreSQL with a daily backup. Copy backups off
the machine. The full steps are at the top of `docker-compose.yml`, and the details in `CLAUDE.md`.

There is no TLS or per-user login built in: expose the services only behind a TLS proxy that authenticates users.

## Tests and development

```bash
uv run pytest                # about 400 tests; offline, the network is mocked
uv run ruff check --fix .    # lint
uv run ruff format .         # format (line length 110)
```

`tests/test_postgres.py` runs against a real server only when `STARDB_TEST_POSTGRES_URL` names a scratch database.
`tests/test_table4.py` checks the SED fit against Table 4 of Lovell et al. (2021) for HD 10647.

Changing `models.py` needs a migration: `uv run alembic revision --autogenerate -m "what changed"` against a
database at the previous revision, then review and commit the file. A test fails if models and migrations differ.

To update the dust model code: `uv lock --upgrade-package artefact`, then run the tests.

Conventions: type hints and docstrings on public functions, readable names, network calls only through
`stardb.ingest`, and each feature with tests and a commit. See `CLAUDE.md` for the data-model rules and the
SED-fitting method in detail.

## Limitations

- The grain size distribution's largest size is fixed at 3 mm, and the dust mass depends on it (1 mm gives about
  20% less, 10 mm about 40% more for HD 10647). Grain composition is astronomical silicate only.
- Scattered light is not modelled. The dust-model fits ignore it because it is faint beyond 4 micron.
- Stellar masses and ages use Gaia FLAME, else MIST isochrones (`config/mist_grid.npz`); a main-sequence star's age from
  temperature and luminosity alone is loose, so read its errors.
- IRS spectra are included for HD 10647 only so far.
- Pan-STARRS1, GLIMPSE and TD-1 were verified on the Harvard VizieR mirror only; GLIMPSE covers the Galactic plane and
  Pan-STARRS1 saturates for bright stars, so most nearby debris-disc hosts have no match in them.
- Jobs cannot be cancelled, and a job interrupted by a restart is marked failed rather than retried.
- No licence file has been added yet.
