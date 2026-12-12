"""Ingest pipeline: turns resolver and catalog results into database rows."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.ingest.simbad import SimbadStar
from avalanchedb.models import Alias, Star, normalize_name


def store_star(session: Session, simbad_star: SimbadStar, queried_name: str | None = None) -> Star:
    """Insert the star, or update it if its SIMBAD oid is already stored. Never creates duplicates.

    Every SIMBAD identifier (and the name the user typed) becomes an alias. A name already owned by a
    different star is skipped, because aliases are unique. Caller commits.
    """
    star = session.scalars(select(Star).where(Star.simbad_oid == simbad_star.oid)).first()
    if star is None:
        star = Star(simbad_oid=simbad_star.oid)
        session.add(star)

    star.main_id = simbad_star.main_id
    star.ra_deg = simbad_star.ra_deg
    star.dec_deg = simbad_star.dec_deg
    star.object_type = simbad_star.object_type
    star.spectral_type = simbad_star.spectral_type
    star.simbad_pm_ra_masyr = simbad_star.pm_ra_masyr
    star.simbad_pm_dec_masyr = simbad_star.pm_dec_masyr

    wanted = [*simbad_star.identifiers, *([queried_name] if queried_name else [])]
    wanted_by_key = {normalize_name(name): " ".join(name.split()) for name in wanted}
    taken = set(
        session.scalars(select(Alias.name_normalized).where(Alias.name_normalized.in_(wanted_by_key)))
    )
    for normalized, name in wanted_by_key.items():
        if normalized not in taken:
            star.aliases.append(Alias(name))
    return star
