"""Bin the Spitzer IRS spectrum of stars into photometric points: writes config/papers/IRSA-IRS-Enhanced.csv.

    uv run python scripts/export_irs_spectrum.py "HD 10647" ["HD 207129" ...]

Positions come from the database (STARDB_DB picks the file, default data/stardb.sqlite), the spectrum from the
IRSA IRS Enhanced Products. Stars already in the CSV are replaced, the others kept. A star without a
spectrum is reported and skipped. Review the CSV and commit it; `refresh` a star to load its rows.
"""

import csv
import os
import sys

from stardb.db import find_star_by_name, make_engine, make_session_factory
from stardb.ingest import irs
from stardb.ingest.papers import CURATED_DIR


def main(names: list[str]) -> int:
    if not names:
        print(__doc__)
        return 2
    url = f"sqlite:///{os.environ['STARDB_DB']}" if os.environ.get("STARDB_DB") else None
    path = CURATED_DIR / f"{irs.BIBCODE}.csv"
    kept: list[dict[str, str]] = []
    if path.exists():
        with open(path, encoding="utf-8", newline="") as handle:
            kept = [row for row in csv.DictReader(handle) if row["object"] not in names]
    new_rows: list[dict[str, str]] = []
    status = 0
    with make_session_factory(make_engine(url))() as session:
        for name in names:
            star = find_star_by_name(session, name)
            if star is None:
                print(f"{name}: not in the database; fetch it first")
                status = 1
                continue
            record = irs.find_spectrum(star.ra_deg, star.dec_deg)
            if record is None:
                print(f"{name}: no IRS Enhanced Products spectrum at its position")
                status = 1
                continue
            spectrum = irs.fetch_spectrum(record)
            bins = irs.bin_spectrum(spectrum)
            new_rows += irs.rows_for(name, bins, spectrum)
            counts = f"{len(spectrum.wave_um)} points in {len(bins)} bins"
            print(f"{name}: {record['object']} ({spectrum.campaign}), {counts}")
    irs.write_csv(path, kept + new_rows)
    print(f"wrote {path}")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
