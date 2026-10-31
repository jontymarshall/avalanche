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

Network: this machine cannot reach the CDS (Strasbourg) servers, but the Harvard SIMBAD mirror works. Set
`STARDB_SIMBAD_SERVER=simbad.harvard.edu` before live SIMBAD calls (default is `simbad.cds.unistra.fr`).
VizieR: CDS is unreachable here too, and HTTPS to the mirrors is blocked, but plain HTTP to two mirrors works:
`STARDB_VIZIER_SERVER=vizier.nao.ac.jp,vizier.china-vo.org STARDB_VIZIER_SCHEME=http` (servers are tried in turn).
Mirrors hold different catalogs and report a down database as an empty table with an error inside, which
`ingest/vizier.py` records as a fetch with status "error", never "no_match". Gaia DR3 is read instead from the ESA archive over
TAP (`service: tap` in catalogs.yaml; HTTPS works), with sources moved back to J2000 by proper motion before
matching. Pan-STARRS1 and GLIMPSE could not be reached on the mirrors. `scripts/verify_catalogs.py <mirrors>` checks catalogs.yaml against live VizieR (2026-10-30).
SIMBAD matches names case- and whitespace-insensitively, but only registered identifiers: `HD 10647` works,
`q1 Eri` does not (SIMBAD calls it `* q01 Eri`). Live-verified for the resolver on 2026-10-29.

## Architecture
```
config/catalogs.yaml        catalog → VizieR ID (or TAP table), columns, units, parameter names
src/stardb/models.py        SQLAlchemy schema (stars, aliases, catalog_fetches, measurements, photometry, disks)
src/stardb/db.py            engine/session factory, init_db()
src/stardb/catalogs.py      load and validate catalogs.yaml
src/stardb/ingest/          simbad.py (resolver), vizier.py (catalog fetch), pipeline.py
src/stardb/ingest/papers.py get_data_from_pdf(session, objects, bibcode): load one paper's curated CSV (config/papers/)
src/stardb/services.py      get_or_fetch_star(), refresh_star(), adopt_astrometry() (query_stars: with the API)
src/stardb/api.py           FastAPI: /star/{name}, /stars?filters, /jobs/{id}
src/stardb/dashboard/       Dash app: single-star page, group page
tests/                      pytest; recorded/fixture API responses, no live network
```

## Data model rules
- Canonical identity: SIMBAD `oid` (unique) + `main_id`. Every queried name is stored in `aliases`.
- Fetching a star (`services.py`): Gaia DR3 first (it gives the proper motion), then the other verified catalogs, each
  searched at its `epoch` (the star's J2000 position moved by its proper motion) so fast movers still match.
  `adopt_astrometry` then sets the adopted parallax, distance (1000/parallax, asymmetric errors) and proper motions.
- `stars` holds **adopted** values. Raw per-catalog values stay in `measurements`.
  - Parallax: Gaia DR3, else Hipparcos (`parallax_source`). `distance_pc` is implied by the adopted parallax.
  - Proper motions come from Gaia DR3.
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
  columns. When catalogs disagree, the one listed first in `catalogs.yaml` wins. No quality flags are stored (decided).

## Paper ingestion
`get_data_from_pdf(session, ["HD 10647", ...], "<bibcode>")` handles one paper per call and any number of objects.
With `config/papers/<bibcode>.csv` present it loads the requested objects' rows. Without it, it fetches the PDF
(ADS token in the `ADS_API_TOKEN` environment variable, then arXiv; or pass `pdf_path`), writes the text to
`data/papers/`, and reports the pages mentioning each object. A Claude session then reads those pages and writes the
standard CSV (schema in `ingest/papers.py`); the CSV is reviewed and committed, and the call is repeated. Only
numbers and citations are stored, never paper text.
Values the code derives itself after ingestion are not taken from papers: dust temperature T_dust, λ0, β, R_bb, f_d,
dust mass and the stellar parameters (lstar, tstar, rstar, mstar). Leave them out of the CSVs. Goal: the code fits the
SED itself and produces one self-consistent set of these values; paper values are not a source for them.
(Not yet done: the SED fit, and the REASONS ingest still stores its own f_d, T_dust, R_bb, dust mass and L/R/T of the star.) Values are filed under `source_key` (default `paper_<bibcode>`).

## Conventions
- ruff (lint + format, line length 110), full type hints, docstrings on public functions.
- Clear names that a non-expert can read. Avoid clever one-liners.
- Network calls go only through `stardb.ingest`. Tests must mock them.
- Each milestone ships with tests and a git commit.
