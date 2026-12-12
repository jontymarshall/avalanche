"""Fit the SED of every stored star that has no fit yet (or of all with --all).

    uv run python scripts/fit_stars.py [--all] [--limit N] [--retry-failed]

Each star is fitted and committed on its own, so the command can be stopped and run again: it continues with
the stars that have no fit. A star whose fit raised an error is reported and left for the next run.
The database is DATABASE_URL, else AVALANCHEDB_DB, else data/avalanchedb.sqlite.
A report is appended to data/fit_report.csv.
"""

import argparse
import csv
import logging
import sys
import time
from pathlib import Path

from sqlalchemy import select

from avalanchedb.db import database_url, init_db, make_engine, make_session_factory
from avalanchedb.models import Star, StellarFit
from avalanchedb.sed.fit import fit_star_sed
from avalanchedb.sed.grids import load_grid

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--all", action="store_true", help="refit stars that already have a fit")
    parser.add_argument(
        "--retry-failed", action="store_true", help="also refit stars whose fit status is not ok"
    )
    parser.add_argument("--limit", type=int, default=None)
    arguments = parser.parse_args()

    logging.basicConfig(level=logging.ERROR, format="%(message)s")
    engine = make_engine(database_url())
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        fitted = dict(session.execute(select(StellarFit.star_id, StellarFit.status)).all())
        todo = [
            star_id
            for star_id in session.scalars(select(Star.id).order_by(Star.id))
            if arguments.all or star_id not in fitted or (arguments.retry_failed and fitted[star_id] != "ok")
        ]
    if arguments.limit:
        todo = todo[: arguments.limit]
    print(f"{len(todo)} stars to fit", flush=True)
    grid = load_grid()
    report_path = ROOT / "data" / "fit_report.csv"
    new_report = not report_path.exists() or report_path.stat().st_size == 0
    started, failures = time.monotonic(), 0
    with report_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if new_report:
            writer.writerow(["star", "star_fit", "mass_source", "disk_fits", "message"])
        for done, star_id in enumerate(todo, start=1):
            with factory() as session:
                star = session.get(Star, star_id)
                name = star.main_id
                try:
                    report = fit_star_sed(session, star, grid=grid)
                    session.commit()
                    disks = "; ".join(f"{kind}: {status}" for kind, status in report.disk_status.items())
                    row = [
                        name,
                        report.stellar_status,
                        report.mass_source or "",
                        disks,
                        report.stellar_message,
                    ]
                except Exception as error:  # noqa: BLE001 - one bad star must not stop the rest
                    session.rollback()
                    failures += 1
                    row = [name, "error", "", "", f"{type(error).__name__}: {error}"[:300]]
            writer.writerow(row)
            handle.flush()
            if row[1] != "ok" or done % 25 == 0:
                minutes = (time.monotonic() - started) / 60
                line = f"[{done}/{len(todo)} {minutes:.1f} min] {row[0]}: {row[1]} {row[4]}"
                print(line[:200], flush=True)
    print(f"done, {failures} errors", flush=True)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
