# stardb: Stars and Circumstellar Disks Database + Dashboard

Local database of stars and their circumstellar (mainly debris) disks. The data is assembled from SIMBAD and VizieR
via `astroquery` and served through a FastAPI backend and a Plotly Dash dashboard.
See `PROJECT_CONTEXT.md` for the full decision log.

## Stack
- Python 3.12, managed with **uv** (`uv sync`, `uv run ...`).
- SQLAlchemy 2.x ORM on SQLite (`data/stardb.sqlite`). Keep it PostgreSQL-compatible: no SQLite-only SQL.
- FastAPI (API), Plotly Dash (dashboard), astroquery (SIMBAD/VizieR), pandas/numpy.
- Users: a research group, fewer than 100k stars, run locally.

## Commands
```bash
uv sync                      # install deps into .venv
uv run pytest                # run tests (offline; network is mocked)
uv run ruff check --fix .    # lint
uv run ruff format .         # format
```
uv was installed by winget. If `uv` is not on PATH, restart the shell.

## Architecture
```
config/catalogs.yaml        catalog → VizieR ID, columns, units, parameter names
src/stardb/models.py        SQLAlchemy schema (stars, aliases, measurements, photometry, disks)
src/stardb/db.py            engine/session factory, init_db()
src/stardb/catalogs.py      load and validate catalogs.yaml
src/stardb/ingest/          simbad.py (resolver), vizier.py (catalog fetch), pipeline.py
src/stardb/services.py      get_or_fetch_star(), query_stars(), refresh_star()
src/stardb/api.py           FastAPI: /star/{name}, /stars?filters, /jobs/{id}
src/stardb/dashboard/       Dash app: single-star page, group page
tests/                      pytest; recorded/fixture API responses, no live network
```

## Data model rules
- Canonical identity: SIMBAD `oid` (unique) + `main_id`. Every queried name is stored in `aliases`.
- `measurements` is long format: one row = one value of one parameter from one catalog, with error, unit,
  catalog, bibcode and fetched_at. Never drop provenance.
- `photometry` is a specialised long table (band, wavelength_um, flux_jy, error, upper limit) used for SEDs.
  Store fluxes in Jy and wavelengths in microns. Convert magnitudes at ingest using the zero point in the config.
- `disks` holds derived and literature disk properties (f_d, T_dust, R_bb, dust mass, radius, inclination, PA).
- The wide view used for filtering is built from `measurements` (pivot). It is not hand-maintained columns.

## Conventions
- ruff (lint + format, line length 110), full type hints, docstrings on public functions.
- Clear names that a non-expert can read. Avoid clever one-liners.
- Network calls go only through `stardb.ingest`. Tests must mock them.
- Each milestone ships with tests and a git commit.
