"""Surveys: named samples of stars, shown on the sample page and used to select it.

A survey is named by its first author and year ("Matra+2025") unless it has a name of its own (its `alias`,
"REASONS"). A survey may be part of another (`parent`): DEBRIS in full, and its A-star, FGK-star and M-star
subsets, which were three papers of one survey. A star in a subset is also in every survey above it. The
definitions are in `config/surveys.yaml`; `sync_surveys` copies them into the database and `seed_members` adds
the stars of the surveys the project already holds (REASONS, SONS).
"""

from pathlib import Path

import pandas as pd
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.db import find_star_by_name
from avalanchedb.models import Star, Survey, SurveyMember, SurveyUnresolved
from avalanchedb.names import name_key

DEFINITIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "surveys.yaml"
MEMBER_COLUMNS = ("surveys", "survey_aliases", "survey_bibcodes")
CROSS_MATCH_HINT = "Cross-match it by coordinates or an alternative name."


def load_definitions(path: Path = DEFINITIONS_PATH) -> list[dict]:
    """The survey definitions in the YAML file (an empty list if there is none)."""
    if not path.exists():
        return []
    return list(yaml.safe_load(path.read_text(encoding="utf-8")).get("surveys") or [])


def _bibcode_text(value: object) -> str | None:
    if not value:
        return None
    return ", ".join(value) if isinstance(value, list | tuple) else str(value)


def upsert_survey(
    session: Session,
    key: str,
    *,
    alias: str | None = None,
    name: str | None = None,
    bibcodes: object = None,
    description: str | None = None,
    parent: str | None = None,
) -> Survey:
    """Make the survey `key` or update it. `parent` is the key of the survey it is part of. Caller commits.
    Raises ValueError for an empty key, an unknown parent or a parent that would make a loop."""
    key = key.strip()
    if not key:
        raise ValueError("a survey needs a key")
    survey = session.scalars(select(Survey).where(Survey.key == key)).first() or Survey(key=key)
    parent_survey = None
    if parent:
        parent_survey = session.scalars(select(Survey).where(Survey.key == parent.strip())).first()
        if parent_survey is None:
            raise ValueError(f"the parent survey {parent!r} does not exist")
        ancestor = parent_survey
        while ancestor is not None:
            if ancestor.key == key:
                raise ValueError("a survey cannot be part of itself")
            ancestor = session.get(Survey, ancestor.parent_id) if ancestor.parent_id else None
    survey.alias, survey.name = alias or None, name or None
    survey.bibcodes, survey.description = _bibcode_text(bibcodes), description or None
    survey.parent_id = parent_survey.id if parent_survey else None
    session.add(survey)
    session.flush()
    return survey


def _exists(session: Session, key: str) -> bool:
    return session.scalars(select(Survey.id).where(Survey.key == key)).first() is not None


def sync_surveys(session: Session, definitions: list[dict] | None = None) -> list[Survey]:
    """Copy the definitions into the database (parents first). Caller commits."""
    pending = list(load_definitions() if definitions is None else definitions)
    made: dict[str, Survey] = {}
    while pending:
        ready = [
            d for d in pending if not d.get("parent") or d["parent"] in made or _exists(session, d["parent"])
        ]
        if not ready:
            raise ValueError(f"survey parents not defined: {[d['parent'] for d in pending]}")
        for definition in ready:
            made[definition["key"]] = upsert_survey(
                session,
                definition["key"],
                alias=definition.get("alias"),
                name=definition.get("name"),
                bibcodes=definition.get("bibcodes"),
                description=definition.get("description"),
                parent=definition.get("parent"),
            )
            pending.remove(definition)
    return list(made.values())


def find_survey(session: Session, text: str | None) -> Survey | None:
    """The survey whose key or alias is `text` (case and spacing aside), else None."""
    wanted = name_key(text or "")
    if not wanted:
        return None
    for survey in session.scalars(select(Survey)):
        if wanted in (name_key(survey.key), name_key(survey.alias or "")):
            return survey
    return None


def add_members(
    session: Session, survey: Survey, names: list[str], bibcode: str | None = None
) -> tuple[int, list[str]]:
    """Put the stored stars called `names` in the survey. Returns (stars added, names not in the database).
    A star already in the survey is left as it is. Caller commits."""
    have = set(session.scalars(select(SurveyMember.star_id).where(SurveyMember.survey_id == survey.id)))
    added, missing = 0, []
    for name in names:
        star = find_star_by_name(session, name)
        if star is None:
            missing.append(name)
            continue
        if star.id not in have:
            session.add(SurveyMember(survey_id=survey.id, star_id=star.id, bibcode=bibcode))
            have.add(star.id)
            added += 1
        keys = {name_key(name), name_key(star.main_id), *(a.name_key for a in star.aliases if a.name_key)}
        for entry in session.scalars(
            select(SurveyUnresolved).where(
                SurveyUnresolved.survey_id == survey.id, SurveyUnresolved.name_key.in_(keys)
            )
        ):
            session.delete(entry)  # the name now has a star
    session.flush()
    return added, missing


def record_unresolved(
    session: Session, survey: Survey, label: str, bibcode: str | None = None, note: str | None = None
) -> bool:
    """Keep a name the survey lists but that has no star yet, so the survey stays complete. True if new.
    A name already in the survey as a star is not recorded. Caller commits."""
    label = " ".join(label.split())
    key = name_key(label)
    if not key:
        return False
    star = find_star_by_name(session, label)
    if (
        star is not None
        and session.scalars(
            select(SurveyMember.id).where(
                SurveyMember.survey_id == survey.id, SurveyMember.star_id == star.id
            )
        ).first()
    ):
        return False
    if session.scalars(
        select(SurveyUnresolved.id).where(
            SurveyUnresolved.survey_id == survey.id, SurveyUnresolved.name_key == key
        )
    ).first():
        return False
    session.add(
        SurveyUnresolved(survey_id=survey.id, label=label[:200], name_key=key[:200], bibcode=bibcode,
                         note=note or f"No star in the database. {CROSS_MATCH_HINT}")
    )  # fmt: skip
    session.flush()
    return True


def unresolved_names(session: Session, survey: Survey) -> list[dict[str, str | None]]:
    """The names listed by the survey and its subsets that have no star yet, with their notes."""
    ids = survey_ids_with_subsets(session, survey)
    rows = session.scalars(
        select(SurveyUnresolved).where(SurveyUnresolved.survey_id.in_(ids)).order_by(SurveyUnresolved.label)
    )
    return [{"label": r.label, "bibcode": r.bibcode, "note": r.note} for r in rows]


def _first_bibcode(survey: Survey) -> str | None:
    return (survey.bibcodes or "").split(",")[0].strip() or None


def _member_names(source: str) -> list[str]:
    """The star names a survey the project holds lists (`members_from` in the definitions)."""
    if source == "reasons":
        from avalanchedb.ingest import reasons

        return [str(target) for target in reasons.read_reasons_csv()["Target"]]
    if source == "sons":
        from avalanchedb.ingest import sons

        return [row.name for row in sons.read_csv()] + [row.name for row in sons.read_geometry_csv()]
    raise ValueError(f"unknown members_from {source!r}")


def seed_members(session: Session, definitions: list[dict] | None = None) -> dict[str, tuple[int, int]]:
    """Add the stored stars of each survey that says where its stars come from. Returns {key: (added,
    not stored)}. Caller commits."""
    result = {}
    for definition in load_definitions() if definitions is None else definitions:
        source = definition.get("members_from")
        survey = session.scalars(select(Survey).where(Survey.key == definition["key"])).first()
        if not source or survey is None:
            continue
        added, missing = add_members(session, survey, _member_names(source), _first_bibcode(survey))
        for label in missing:  # the survey lists them: keep them, to be fetched or cross-matched
            record_unresolved(session, survey, label, _first_bibcode(survey))
        result[survey.key] = (added, len(missing))
    return result


def _children(session: Session) -> dict[int | None, list[Survey]]:
    tree: dict[int | None, list[Survey]] = {}
    for survey in session.scalars(select(Survey)):
        tree.setdefault(survey.parent_id, []).append(survey)
    return tree


def survey_ids_with_subsets(session: Session, survey: Survey) -> list[int]:
    """The survey's id and the ids of every survey below it."""
    tree, found, stack = _children(session), [], [survey]
    while stack:
        current = stack.pop()
        found.append(current.id)
        stack.extend(tree.get(current.id, []))
    return found


def survey_star_ids(session: Session, survey: Survey) -> set[int]:
    """The ids of the stars in the survey, including those of its subsets."""
    ids = survey_ids_with_subsets(session, survey)
    return set(session.scalars(select(SurveyMember.star_id).where(SurveyMember.survey_id.in_(ids))))


def membership_columns(session: Session) -> pd.DataFrame:
    """Per star (indexed by star_id): `surveys` (keys), `survey_aliases` and `survey_bibcodes`, each a list
    joined by ", " of the surveys the star is in, subsets and the surveys above them, without repeats."""
    by_id = {s.id: s for s in session.scalars(select(Survey))}
    rows = session.execute(select(SurveyMember.star_id, SurveyMember.survey_id, SurveyMember.bibcode)).all()
    keys: dict[int, list[str]] = {}
    aliases: dict[int, list[str]] = {}
    bibcodes: dict[int, list[str]] = {}

    def put(table: dict[int, list[str]], star_id: int, value: str | None) -> None:
        if value and value not in table.setdefault(star_id, []):
            table[star_id].append(value)

    for star_id, survey_id, bibcode in rows:
        put(bibcodes, star_id, bibcode)
        survey = by_id.get(survey_id)
        while survey is not None:  # the survey, then every survey above it
            put(keys, star_id, survey.key)
            put(aliases, star_id, survey.alias)
            for code in (survey.bibcodes or "").split(","):
                put(bibcodes, star_id, code.strip())
            survey = by_id.get(survey.parent_id) if survey.parent_id else None
    frame = pd.DataFrame(
        {
            "surveys": {k: ", ".join(v) for k, v in keys.items()},
            "survey_aliases": {k: ", ".join(v) for k, v in aliases.items()},
            "survey_bibcodes": {k: ", ".join(v) for k, v in bibcodes.items()},
        }
    )
    frame.index.name = "star_id"
    return frame.reindex(columns=list(MEMBER_COLUMNS))


def list_surveys(session: Session) -> list[dict[str, object]]:
    """Every survey with its details and the number of stars in it (subsets included), by key."""
    by_id = {s.id: s for s in session.scalars(select(Survey))}
    rows = []
    for survey in sorted(by_id.values(), key=lambda s: s.key.lower()):
        rows.append(
            {
                "key": survey.key,
                "alias": survey.alias,
                "name": survey.name,
                "bibcodes": survey.bibcodes,
                "description": survey.description,
                "parent": by_id[survey.parent_id].key if survey.parent_id in by_id else None,
                "stars": len(survey_star_ids(session, survey)),
                "unresolved": len(unresolved_names(session, survey)),
            }
        )
    return rows


def star_names_in(session: Session, survey: Survey) -> list[str]:
    """The main ids of the stars in the survey (subsets included), sorted."""
    ids = survey_star_ids(session, survey)
    return sorted(session.scalars(select(Star.main_id).where(Star.id.in_(ids)))) if ids else []
