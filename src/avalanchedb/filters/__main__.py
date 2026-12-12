"""Filter library tools: `uv run python -m avalanchedb.filters missing` lists the photometry bands in the
database that have no filter (AVALANCHEDB_DB picks the database file; the default is data/avalanchedb.sqlite).

Those bands are fitted at one wavelength. To add one, name its SVO filter in config/filters.yaml and run
scripts/fetch_filters.py.
"""

import sys
from collections import Counter

from sqlalchemy import func, select

from avalanchedb.db import database_url, make_engine, make_session_factory
from avalanchedb.filters.bands import missing_bands
from avalanchedb.models import Photometry
from avalanchedb.sed.fit import STAR_ONLY_BAND_PREFIXES
from avalanchedb.sed.stellar import STELLAR_MIN_UM


def missing_report(session) -> list[tuple[str, int]]:  # noqa: ANN001
    """(band, number of stars with it) for every band the fits use that has no filter, most used first.

    Star-only fluxes and bands shortward of 0.3 micron are not fitted, so they are left out."""
    rows = session.execute(
        select(Photometry.band, func.count(func.distinct(Photometry.star_id)))
        .where(Photometry.wavelength_um >= STELLAR_MIN_UM)
        .group_by(Photometry.band)
    ).all()
    stars = Counter({band: count for band, count in rows if not band.startswith(STAR_ONLY_BAND_PREFIXES)})
    return [(band, stars[band]) for band in sorted(missing_bands(stars), key=lambda b: (-stars[b], b))]


def main(argv: list[str]) -> int:
    if argv[:1] != ["missing"]:
        print(__doc__)
        return 2
    with make_session_factory(make_engine(database_url()))() as session:
        report = missing_report(session)
    if not report:
        print("Every photometry band in the database has a filter.")
        return 0
    print("Bands without a filter (fitted at one wavelength):")
    for band, count in report:
        print(f"  {band:24s} {count} star{'s' if count != 1 else ''}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
