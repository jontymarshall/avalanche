# Project Context: Avalanche (Stars and Circumstellar Disks Database + Dashboard)

This is the decision log. The sections up to "Next Steps" record the plan as agreed on 2026-10-29; where they
differ from the table below, the table is current. `README.md` describes the project as it is.

## Changes since the original plan (as of 2026-12-12)

| Topic | Now |
|---|---|
| Name | The project is **Avalanche**; the Python package, commands and database use the name `avalanchedb` (renamed from `stardb` on 2026-12-12). |
| Database | **PostgreSQL** (Alembic migrations, daily backups), switched on this machine 2026-12-11. SQLite is the fallback and what the tests use. |
| Login | Guest, user and admin roles with accounts and API tokens (the plan had no authentication). |
| Jobs | Kept in a table; optionally run by a separate worker. |
| Stellar models | BT-NextGen by default, PHOENIX-ACES selectable. |
| Disk models | Modified blackbody, plus artefact dust models at an assumed and a resolved radius. |
| Surveys | Named samples of stars, with an Administration page to manage and ingest them. |
| Papers | Read into unreviewed CSVs by Claude Code where no reviewed CSV exists. |

## Goal
Build a Python application with a database of stars and circumstellar disks, served through an interactive web dashboard.

- Data is assembled via API calls to SIMBAD and VizieR using `astroquery`, driven by a curated list of catalogs.
- The user queries a star in the dashboard.
  - If the star is in the database, show it.
  - If not, fetch and assemble its data, append it to the database, and show it automatically.
- The dashboard must support:
  - Single-source view.
  - Group view: sources from the database filtered by constraints on any field.

## Role and Style Instructions for Claude
- Act as an expert in Python, SQL, pandas, numpy, scikit-learn, web deployment (API ingest/serve), dashboard UI design, and interactive tables/graphs.
- Be as concise as possible.
- Code: follow standard formatting (ruff/black, type hints), use clear naming, keep it readable by a non-expert.
- Ask clarifying questions when any design requirement is unclear.
- Interview the user on use case, functionality, project structure, and design.
- Follow a step-by-step decision process and summarize decisions with reasoning.

## Key Decisions and Reasoning

| Decision | Recommendation | Reasoning |
|---|---|---|
| Database | SQLite first, via SQLAlchemy | Zero setup. SQLAlchemy allows a later move to PostgreSQL without rewrites. |
| Schema | Hybrid: `stars` (core fields), `disks` (disk properties), `measurements` (long format: star_id, parameter, value, error, unit, catalog, bibcode) | Catalogs differ widely. A long table keeps provenance and avoids hundreds of sparse columns. |
| Filtering | Wide "view" (pivoted table or SQL view) built from `measurements` | Dashboard can filter on any field with simple queries. |
| Identity | SIMBAD `main_id` and `oid` as canonical keys, plus an `aliases` table | The same star has many names. Prevents duplicates. |
| Catalog config | YAML file mapping each catalog to its VizieR ID, columns, units, parameter names | New catalogs are added via config, not code. |
| Backend | FastAPI (`/star/{name}`, `/stars?filters`) | Clean, testable API layer, deployable standalone. |
| Dashboard | Plotly Dash (alternative: Streamlit) | Interactive tables and linked plots, deployable as a standalone service. |
| Fetch-on-miss | Background job with a status indicator in the UI | SIMBAD/VizieR calls take seconds to minutes. Blocking the UI is poor UX. |
| Deployment | Docker container, hosted DB if multi-user | Reproducible, works on any host. |

## Proposed Project Structure

```
project/
├── CLAUDE.md              # conventions, commands, architecture notes
├── config/catalogs.yaml
├── src/avalanchedb/
│   ├── models.py          # SQLAlchemy schema
│   ├── ingest/            # simbad.py, vizier.py, pipeline.py
│   ├── services.py        # get_or_fetch_star(), query_stars()
│   ├── api.py             # FastAPI
│   └── dashboard/         # Dash app
├── tests/                 # recorded API responses
└── pyproject.toml
```

## Development Plan (Claude Code workflow)

1. Write `CLAUDE.md` first: goal, stack, naming/formatting rules (ruff, type hints), how to run tests.
2. Use plan mode for each milestone and review the plan before code is written.
3. Build in vertical milestones, each with tests and a git commit:
   1. Schema and DB layer
   2. SIMBAD resolver (name -> canonical star)
   3. VizieR ingestion for one catalog, then the config-driven version
   4. `get_or_fetch_star()` (DB-or-fetch logic)
   5. API
   6. Single-star dashboard page
   7. Multi-source table, filters, and plots
   8. Background fetching, caching, rate limiting
   9. Docker and deployment
4. Mock network calls in tests (`vcrpy` or fixtures) so tests run offline.
5. Add hooks (ruff and pytest on edit). Use a subagent for catalog-mapping research if needed.

## Main Risks
- VizieR column names, units, and epochs are inconsistent across catalogs. The normalization layer is the hardest part.
- Cone-search crossmatches can return the wrong object. Needs a match radius and proper-motion handling.
- Services rate-limit and time out. Needs retries and caching.

## Answered Questions (2026-10-29)

| Question | Answer | Consequence |
|---|---|---|
| Users and scale | Research group, <100k stars | SQLite is fine. Keep the SQL portable to PostgreSQL. |
| Stack | Dash + FastAPI | As proposed. |
| Deployment | Local machine | No auth. Docker deferred to the last milestone (optional). Python via uv. |
| Catalogs | Strömgren uvby (Paunzen 2015), Tycho-2 (Høg 2000), AKARI IRC (Ishihara 2010), IRAS (Beichman 1988), JCMT SCUBA/SCUBA-2 450/850 µm (e.g. SONS, Holland 2017), Gaia DR3, 2MASS, WISE, Herschel, Spitzer, ALMA/mm surveys | Mostly photometry, so a dedicated `photometry` table (flux in Jy, λ in µm) drives the SED. The list is config-driven and can grow. |
| Disk parameters | IR/submm excess + SED fit, dust mass / flux, resolved geometry | `disks` table holds f_d, T_dust, R_bb, M_dust, R_disk, inclination, PA, with source (fit vs literature). |
| Single-star view | Parameter table + refs, SED plot, aliases + SIMBAD link | No sky viewer. |
| Group view | Any-vs-any scatter/histogram, CSV export | No HR diagram or sky map for now. |
| Staleness | Manual refresh button | `fetched_at` stored on every measurement. |
| Crossmatch provenance | `catalog_fetches` table | Records matched / no_match / error, source ID, separation and candidate count for each (star, catalog). Lets wrong matches be audited. |
| Catalog conflicts | Config order wins | Group view uses the first-listed catalog. The single-star view shows every value. |
| Disk filtering | Primary disk joined as `disk_*` columns | `is_primary` flag, at most one per star. |
| Quality flags | Not stored | Only `is_upper_limit` is kept. |

## Next Steps
All the milestones of the development plan are done. Open items are under "Future action items".

## Before finalizing (reminder, added 2026-10-31)
Live-test the three external services on the machine and network the project will actually run on, using the real
default servers (unset the mirror overrides first):

- [x] **SIMBAD**: live-tested by the user, 2026-12-10 (`resolve_name`; also tau Cet and a name that does not exist).
- [x] **VizieR**: live-tested by the user, 2026-12-10 (`scripts/verify_catalogs.py`, then `get_or_fetch_star(session, "tau Cet")`).
  Pan-STARRS1, GLIMPSE and TD-1 were also checked on the Harvard mirror on 2026-11-18 (`verified: true`; GLIMPSE columns fixed to `F(3.6)`...).
- [x] **ADS**: live-tested by the user, 2026-12-10 (`get_data_from_pdf` without `pdf_path`). `ADS_API_TOKEN` is set in the user's
  environment with `setx` (a new shell is needed to see it).
- The results of the three tests were reported by the user; the details were not recorded here. Still unchecked: that Gaia DR2
  (`gaia_dr2`) can be verified on some mirror (CLAUDE.md), and the CDS servers, which this machine cannot reach.
- [x] TD-1 flux unit checked 2026-11-18 on Vega, Sirius, Fomalhaut (VizieR unit cW/(nm m2); Vega 2740 A 3.123e-9 -> 782 Jy). Its positions are epoch 1950 (set `epoch: 1950.0`; before, 3 arcsec matching never found a star).

## Future action items
- [ ] **Predicted millimetre fluxes and JWST filters** (added 2026-12-11). (a) Generate predicted flux densities from each star's
  fitted dust model, as in Table A1 of 2026MNRAS.545f2221M (ALMA Band 6, 1.3 mm, and Band 1, 7 mm), with errors; they are model
  values, so we derive them ourselves and do not take them from papers (total disk mass likewise comes from our modelling).
  (b) Download the JWST NIRCam and MIRI filter curves from SVO into `config/filters/` and map their bands in
  `config/filters.yaml`, so JWST photometry can be integrated and predicted.
- [ ] **Extend the stellar model grid in temperature and log g** (added 2026-12-05; partly done 2026-12-10: a BT-NextGen grid, Teff 3000-30000 K
  and log g 3.0-5.0, is built and selectable with `AVALANCHEDB_MODEL_GRID=btnextgen`, see CLAUDE.md "Model grid"; still open: the 3000 K floor (BT-NextGen
  starts at 3000 K too: BT-Settl or PHOENIX-ACES to 2300 K for M dwarfs). Refitting the database and choosing the default
  were done 2026-12-10). `config/phoenix_grid.npz` covers Teff
  3000-12000 K, log g 3.5-4.5 and [M/H] -0.5 to +0.5. In the main database (1,092 fitted stars) 96 sit at the 12000 K ceiling
  (their Teff, L, R and disk fits are unreliable, yet their status is "ok"; e.g. Vega), 11 at the 3000 K floor, 80 at
  log g 3.5 and 130 at log g 4.5. Cooler stars and a wider log g range should be available from PHOENIX-ACES itself;
  above 12000 K another model library is needed (candidates: ATLAS9 / Castelli-Kurucz, TLUSTY), joined consistently with
  PHOENIX. Then rebuild the grid, update its SHA-256, review the log g prior and extinction for hot stars, and refit
  (`scripts/fit_stars.py --all`).
- [x] **artefact dust model for the `assumed_radius` and `resolved_radius` fits** (done 2026-11-03; `avalanchedb/sed/dust.py`).
  Dust mass, size exponent q and smallest grain size are fitted for a belt at the assumed or resolved radius (see
  CLAUDE.md, "Dust model"). Found in artefact 0.0.6 and fixed upstream in 0.0.7 (2026-11-03): q was the exponent of dn/dlna, and its emission scale
  factor did not conserve energy (8x too bright for 1 mm grains at 50 au). We worked around both, and now use 0.0.7 as it is;
  HD 10647 results moved by 0.1% or less.
  An inner belt (BIC-tested second artefact belt) was added the same day: HD 10647 chi2/dof 154/16 -> 66/14 (free
  blackbody 28/14); it sits at 0.7 au / 350 K, near its smallest allowed radius. Open: 850 and 1260 micron are still
  4 sigma short (about 2x), q is steep (-4.1) with amin about 4.5 micron, so other grain compositions (artefact has one
  composition file) or porosity are the next things to try; the model curves show ripples at 0.3-3 mm from interpolating
  between grain sizes; scattered light is not modelled; radius uncertainty is not propagated
  through the dust model (it is fixed for each fit); report these findings upstream to artefact.
- [x] **Check against Lovell et al. (2021) Table 4** (done 2026-11-03; `tests/test_table4.py`, skipped without the PHOENIX cache).
  q1 Eri (HD 10647) fitted with the paper's photometry: Teff 6226 +83/-89 K (paper 6100 +-100), L 1.55 (1.55), R 1.07 (1.11),
  photosphere 100 and 47 uJy at 856 micron and 1.25 mm (99 and ~46). The disk differs: our free fit gives a 61 K cold
  modified blackbody plus a 500 K warm one at its upper bound, against the paper's 41 K and 101 K; Table 4 lacks the Spitzer
  IRS spectrum that pins the paper's inner component. The paper's table has a bad I-band entry (8.757 mag). With the ALMA
  Band 7 856 micron flux (13.2 mJy, absent from our database) the millimetre points fit within 1.5 sigma and q becomes -3.66,
  so the HD 10647 millimetre mismatch came mostly from the data set. Done 2026-11-03: ALMA B7, ATCA and SPIRE 504 micron added (`config/papers/2021MNRAS.506.1978L.csv`) and the IRS spectrum
  (`ingest/irs.py`, 14 bins, `config/papers/IRSA-IRS-Enhanced.csv`). Result for HD 10647: the 5-35 micron spectrum is fitted well
  by the star plus a hot inner belt (0.6 au, 365 K, f_d 1.3e-4; widening its allowed radii changes nothing), not the paper's 101 K
  / 9.5 au belt; chi2/dof 154/29 for the dust model, 55/29 for the free blackbody. The millimetre points (ALMA 856 and 1260,
  SCUBA-2, SPIRE 504, ATCA 6.76 mm at 5 sigma) all lie above the model, which needs a spectral index near 2.4 at mm wavelengths
  against the far-infrared's steep slope. Our Herschel catalogue fluxes (SPIRE 250 0.25 Jy, PACS 160 0.571 Jy) are 14-25% below
  Sibthorpe+2018's (0.312, 0.651), as expected of point-source fluxes for a resolved disk (SPIRE 250 pulls -5 sigma), and both sets
  were in the database. Decided and done 2026-11-03: a paper's flux replaces the catalog's in the same filter (CLAUDE.md,
  "Photometry used"). HD 10647 dust model chi2/dof 154/29 -> 84/26 (free blackbody 51/26); SPIRE 250 and 504 pulls
  -4.9 and +4.8 -> -1.4 and +1.7. Left: ATCA 6.76 mm (5 sigma above a model that has almost nothing there) and SCUBA-2 850 (+2.6).
  SPIRE values come from Lovell+2021 Table 4, which attributes them to Sibthorpe+2018 (their Table A1 has no SPIRE).
- [x] **Band-integrated model fluxes** (done 2026-11-03; `avalanchedb/filters/`, `config/filters.yaml`, `config/filters/`). Filter
  curves come from SVO plus ALMA spectral-window and Spitzer IRS top-hat filters; fits integrate the model over each
  band with the catalog's reference spectrum. Own integration rather than pyphot (pyphot 2.1 does not import on
  Windows without a stand-in for `fcntl`; it is used for cross-checks and export). Bands without a filter are fitted at
  one wavelength and reported. Still open: fitting magnitudes directly (Vega/AB) instead of converting at ingest;
  filters for ASAS and TD1 (not mapped; TD1 is shortward of the fit); the colour tables in `sed/colour.py` now serve
  only unmapped bands and cross-check the filter integrals.
- [ ] **Take [Fe/H] (and log g) from stellar-parameter catalogues** (added 2026-11-02). Photometry does not constrain
  [Fe/H] (it barely constrains log g), so the PHOENIX fit uses priors (log g around the Gaia GSP-Phot value, sigma 0.3,
  else 4.4 +- 0.5; [Fe/H] 0 +- 0.3; decided, kept). Ingest catalogues of spectroscopic or other stellar parameters (Gaia
  and others, as `kind: measurement` columns in `catalogs.yaml`) and, where a star has a catalogue [Fe/H] or log g,
  centre the prior on it with the catalogue's own uncertainty instead of the defaults, recording the source in
  `stellar_fits.message`. Needs a priority order between catalogues (as for parallax) and the same menu rule: show the
  fitted `logg` / `feh`, hide the raw catalogue copies.
- [x] **Download everything about a star as JSON** (added 2026-11-02; done: the star page's "Download JSON" button). A button on the star page that downloads one JSON
  file with all stored data for the source: adopted values, names, catalog queries, photometry, measurements, disks and
  observations, the stellar and disk SED fits (including the warm component and the priors used), and the SED curves.
  `GET /star/{name}` and `GET /sed/{name}` already return most of it; this needs one combined endpoint and a download
  button (`dcc.Download`), plus a version number in the file so its layout can change.

## Deployment hardening (2026-11-04)
Plan in order: (1) ship the grid cache and remove fetch-on-GET, (2) bearer tokens on the job endpoints, (3) persistent jobs
and an audit table, (4) PostgreSQL with Alembic and backups, (5) a separate worker and a hardened container.
- [x] 1 and 2 done: `config/phoenix_grid.npz` (checked by SHA-256), no GET starts a job, `avalanchedb/auth.py` tokens, read-only
  dashboard without a token, `avalanchedb.serve` refuses an open listener beyond localhost. A login proxy (TLS) is still to be set up
  for a public deployment; the dashboard cannot tell visitors apart.
- [x] 3 done (2026-11-04): `jobs` table with submitter and times, kept as the audit trail, interrupted jobs failed at start-up.
  Still one process owns the jobs (a second would fail the first's running jobs at start-up); a separate worker is step 5.
- [x] 4 done (2026-11-04): `DATABASE_URL`, Alembic baseline, `avalanchedb.migrate`, SQLite copy script, two roles, `pg_dump` backup,
  compose `db` + `backup` profile; run against a real PostgreSQL 16 (pgserver), not through Docker (the daemon was off).
  Backups still need copying off the machine; the Docker setup is untested.
- [x] 5 done (2026-11-04): `avalanchedb.worker` and `AVALANCHEDB_JOBS=external` (atomic claim, progress in the table, per-worker recovery,
  heartbeat check, queue age in `/health`); migration 0002; two-stage image pinned by digest, unprivileged, read-only, no
  capabilities, limits; compose `worker` profile. Built and run in Docker Desktop (API container queued a fit, worker container ran it) and
  across real processes on PostgreSQL 16. Left: a TLS login proxy, off-machine backups, retries and cancellation for jobs,
  Linux permissions and the `db` / `backup` services untried, image is 1.4 GB.

## artefact 0.1.0 (2026-11-17)
Locked to commit 3133cf0 (was 0.0.7). It became a package with shipped optical constants, filters and PHOENIX models, a native
`dtype="multi"` (several belts) and a scattered-light method. dust_cloud needed no change. Commit 3133cf0 failed to import (`@jit` NameError); dust_cloud
worked around it briefly, and the workaround was removed once upstream fixed it (eb235c9). HD 10647 and tau Cet fits are identical to the
0.0.7 results. Possible later work: use artefact's multi-belt disc for the inner belt, its scattered light, and its shipped
optical constants (the committed astrosil.lnk has the same numbers).
