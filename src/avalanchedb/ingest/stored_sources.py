"""Apply the values already held in the repository's files (paper CSVs, SONS tables) to a star.

Fetching a star queries the live catalogs; this module adds what the project has curated from papers, so that
everything the SED fit needs is in the database after one call and the fit never reads files:

    config/papers/<bibcode>.csv     reviewed paper CSVs (see `avalanchedb.ingest.papers`)
    data/papers/<bibcode>.csv       machine-read paper CSVs
    config/sons_*.csv               SONS survey tables 2-4 (see `avalanchedb.ingest.sons`)
    config/reasons_table.csv        REASONS (ALMA) survey table (see `avalanchedb.ingest.reasons`)

No network is used. A star is matched by any of its stored names.
"""

import logging
from pathlib import Path

from sqlalchemy.orm import Session

from avalanchedb.ingest import papers, reasons, sons
from avalanchedb.models import Star
from avalanchedb.names import name_key

logger = logging.getLogger(__name__)


def bibcode_from_stem(stem: str) -> str:
    """Undo `papers.paper_stem` for a file name: "2025A_A...693A.151M" -> "2025A&A...693A.151M"."""
    return stem.replace("_", "&")


def star_names(star: Star) -> set[str]:
    """Every stored name of a star, normalised for comparison with a paper's labels."""
    return {name_key(alias.name) for alias in star.aliases} | {name_key(star.main_id)}


def apply_paper_csvs(session: Session, star: Star, directory: Path | None = None) -> list[str]:
    """Store the rows of every paper CSV that mentions `star`; return their bibcodes. Caller commits.

    Without `directory`: the reviewed CSVs, and the machine-read ones of papers that have no reviewed CSV."""
    names = star_names(star)
    applied = []
    if directory is not None:
        paths = sorted(directory.glob("*.csv"))
    else:
        reviewed = sorted(papers.CURATED_DIR.glob("*.csv"))
        known = {path.name for path in reviewed}
        paths = reviewed + [p for p in sorted(papers.CACHE_DIR.glob("*.csv")) if p.name not in known]
    for path in paths:
        rows, problems = papers.read_paper_csv(path)
        for problem in problems:
            logger.warning("%s: %s", path.name, problem)
        mine = [row for row in rows if name_key(row.label) in names]
        if not mine:
            continue
        bibcode = bibcode_from_stem(path.stem)
        papers.store_paper_rows(session, star, mine, bibcode, f"paper_{path.stem}")
        applied.append(bibcode)
    return applied


def apply_sons_tables(
    session: Session,
    star: Star,
    photometry_path: Path = sons.DEFAULT_SONS_PATH,
    geometry_path: Path = sons.DEFAULT_GEOMETRY_PATH,
) -> bool:
    """Store the star's SONS photometry and geometry from the survey tables; True if it is in them. No commit.

    Used only when no paper CSV holds the SONS paper for the star, so a point is never stored twice.
    """
    names = star_names(star)
    photometry = [r for r in sons.read_csv(photometry_path) if name_key(r.name) in names]
    geometry = [r for r in sons.read_geometry_csv(geometry_path) if name_key(r.name) in names]
    for row in photometry:
        sons.store_sons_row(session, star, row)
    if photometry or geometry:
        sons.store_sons_geometry(session, star, geometry)
        sons.refresh_star_orientation(star)
    return bool(photometry or geometry)


def apply_reasons_table(session: Session, star: Star, path: Path = reasons.DEFAULT_REASONS_PATH) -> bool:
    """Store the star's REASONS fluxes, geometry, distance and age from the survey table; True if found."""
    names = star_names(star)
    frame = reasons.read_reasons_csv(path)
    for _, row in frame.iterrows():
        if name_key(reasons.simbad_name(str(row["Target"]))) in names:
            reasons.store_reasons_row(session, star, row)
            return True
    return False


def apply_stored_sources(session: Session, star: Star) -> list[str]:
    """Apply every stored source that mentions `star`; return their bibcodes. Caller commits."""
    applied = apply_paper_csvs(session, star)
    if sons.SONS_BIBCODE not in applied and apply_sons_tables(session, star):
        applied.append(sons.SONS_BIBCODE)
    if apply_reasons_table(session, star):
        applied.append(reasons.REASONS_BIBCODE)
    return applied
