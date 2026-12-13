# Avalanche, static copy

A read-only copy of the Avalanche dashboard (see [the main README](../README.md)) that needs no
server or database: `export.py` writes the data to files, and the page in `site/` reads them in the browser.
It can be hosted on GitHub Pages or any other file host. This is a local trial; it has not been published.

## Build and view

Run these from the repository's top folder, with the database running.

```powershell
uv run python static/export.py
```

```powershell
uv run python -m http.server 8765 --bind 127.0.0.1 --directory static/site
```

Then open http://127.0.0.1:8765/. Opening `index.html` as a file does not work: the browser will not let it
read the data.

## What is exported

The stars in the predefined surveys, which is what a guest of the live site can list. `--all` exports every
stored star. Run the export again whenever the database changes. The database is only read.

## What it cannot do

No sign-in or roles, and no fetching, re-fitting, ingesting or administration. Do those in Avalanche, then
export again.

## Before publishing

- Everything in `site/` becomes public and can be copied as a whole.
- `site/data/` and `site/vendor/` are left out of git (`.gitignore`), so the data does not pile up in the
  repository's history. GitHub Pages cannot serve `static/` directly from a branch: push the built `site/` to
  a `gh-pages` branch, or upload it as a Pages artifact. No script for that exists yet.
- The pages' text is made by Avalanche's own code, but the filters and plots are a separate JavaScript
  version of the dashboard's, so a change to the dashboard is not copied here by itself.
