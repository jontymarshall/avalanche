"""Import the stars of a CSV table (star names in the first column) into the database.

    uv run python scripts/import_star_list.py E:/mydata/cao2023/Table1.csv [--workers N] [--limit N]
    (--column names the column with the star names, if it is not the first)

Text between dollar signs at the end of a name (superscript footnote marks) is removed first. Each new
star's SED is fitted too (--no-fit leaves it out). Stars already in the database are skipped, so the command
can be repeated after an interruption. A report is added to data/import_<file name>.csv (one line per name:
added, already_stored, not_found or failed). The database is DATABASE_URL, else AVALANCHEDB_DB, else
data/avalanchedb.sqlite, like the API; the SIMBAD and VizieR servers are those of AVALANCHEDB_SIMBAD_SERVER
and AVALANCHEDB_VIZIER_SERVER (the Harvard mirrors by default).
"""

import argparse
import csv
import logging
import sys
import time
from collections import Counter
from pathlib import Path

from sqlalchemy.orm import Session

from avalanchedb.db import database_url, init_db, make_engine, make_session_factory
from avalanchedb.ingest.starlist import import_star_names, read_star_names
from avalanchedb.models import Star
from avalanchedb.sed.fit import fit_star_sed
from avalanchedb.services import get_or_fetch_star
from avalanchedb.surveys import CROSS_MATCH_HINT, add_members, find_survey, record_unresolved, sync_surveys

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("csv_file", type=Path)
    parser.add_argument(
        "--column", default=0, help="name of the column with the star names (default: the first)"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="stars fetched at the same time (default 1 on SQLite, which has one writer; 2 on PostgreSQL)",
    )
    parser.add_argument("--limit", type=int, default=None, help="only the first N names (to try the import)")
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--no-fit", action="store_true", help="do not fit the SED of each new star")
    parser.add_argument(
        "--survey", default=None, help="a survey (key or alias, see config/surveys.yaml) to add every star to"
    )
    parser.add_argument(
        "--bibcode", default=None, help="the paper that lists these stars, kept with the survey"
    )
    arguments = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    names = read_star_names(arguments.csv_file, arguments.column)
    if arguments.limit:
        names = names[: arguments.limit]
    report_path = arguments.report or ROOT / "data" / f"import_{arguments.csv_file.stem}.csv"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    engine = make_engine(database_url())
    init_db(engine)
    factory = make_session_factory(engine)
    workers = arguments.workers or (1 if engine.dialect.name == "sqlite" else 2)
    print(f"{len(names)} stars from {arguments.csv_file}; report: {report_path}", flush=True)

    def fetch(session: Session, name: str) -> Star:
        return get_or_fetch_star(session, name, fit=None if arguments.no_fit else fit_star_sed)

    counts: Counter[str] = Counter()
    started = time.monotonic()
    new_report = not report_path.exists() or report_path.stat().st_size == 0
    with report_path.open("a", encoding="utf-8", newline="") as handle:  # a repeated run adds to the report
        writer = csv.writer(handle)
        if new_report:
            writer.writerow(["name", "status", "main_id", "message"])
        for done, result in enumerate(import_star_names(factory, names, fetch, workers=workers), start=1):
            counts[result.status] += 1
            writer.writerow([result.name, result.status, result.main_id, result.message])
            handle.flush()
            if result.status != "already_stored" or done % 50 == 0:
                minutes = (time.monotonic() - started) / 60
                print(
                    f"[{done}/{len(names)} {minutes:.1f} min] {result.name}: {result.status} {result.main_id}"
                    f" {result.message}".rstrip(),
                    flush=True,
                )
    if arguments.survey:
        with factory() as session:
            sync_surveys(session)
            survey = find_survey(session, arguments.survey)
            if survey is None:
                print(f"no survey {arguments.survey!r}: nothing added to it", flush=True)
            else:
                added, missing = add_members(session, survey, names, arguments.bibcode)
                for label in missing:  # a survey is complete: the names with no star are kept, to cross-match
                    record_unresolved(session, survey, label, arguments.bibcode)
                session.commit()
                print(
                    f"{survey.key}: {added} stars added, {len(missing)} names kept with no star", flush=True
                )
                if missing:
                    print(f"WARNING: {', '.join(missing[:10])}. {CROSS_MATCH_HINT}", flush=True)
    print("done:", dict(counts), flush=True)
    sys.exit(1 if counts["failed"] else 0)


if __name__ == "__main__":
    main()
