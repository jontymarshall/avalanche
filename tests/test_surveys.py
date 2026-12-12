import pytest
from sqlalchemy import select

from avalanchedb.models import Alias, Star, Survey
from avalanchedb.services import UnknownSurveyError, filtered_stars, resolve_names
from avalanchedb.surveys import (
    add_members,
    find_survey,
    list_surveys,
    membership_columns,
    seed_members,
    survey_star_ids,
    sync_surveys,
    upsert_survey,
)


def add_star(session, oid: int, name: str) -> Star:  # noqa: ANN001
    star = Star(simbad_oid=oid, main_id=name, ra_deg=float(oid), dec_deg=0.0)
    star.aliases.append(Alias(name))
    session.add(star)
    session.flush()
    return star


@pytest.fixture
def debris(session):  # noqa: ANN001, ANN201
    """DEBRIS in parts: an A-star subset and an M-star subset, with three stars."""
    for oid, name in [(1, "HD 1"), (2, "HD 2"), (3, "HD 3")]:
        add_star(session, oid, name)
    whole = upsert_survey(session, "DEBRIS", alias="DEBRIS", name="Herschel DEBRIS")
    a_stars = upsert_survey(session, "Thureau+2014", name="A stars", bibcodes=["2014X"], parent="DEBRIS")
    m_stars = upsert_survey(session, "Kennedy+2018", name="M stars", bibcodes="2018Y", parent="DEBRIS")
    add_members(session, a_stars, ["HD 1"], "2014X")
    add_members(session, m_stars, ["hd2"], "2018Y")  # any spelling of a stored name
    session.commit()
    return whole


def test_a_survey_includes_its_subsets(session, debris) -> None:  # noqa: ANN001
    assert len(survey_star_ids(session, debris)) == 2
    assert len(survey_star_ids(session, find_survey(session, "thureau+2014"))) == 1
    assert find_survey(session, "debris") is debris and find_survey(session, "nothing") is None


def test_membership_columns_give_keys_aliases_and_bibcodes(session, debris) -> None:  # noqa: ANN001
    table = membership_columns(session)
    first = table.loc[session.scalars(select(Star.id).where(Star.main_id == "HD 1")).one()]
    assert first["surveys"] == "Thureau+2014, DEBRIS"  # the subset, then the survey above it
    assert first["survey_aliases"] == "DEBRIS"
    assert first["survey_bibcodes"] == "2014X"
    assert "HD 3" not in table.index  # not in any survey


def test_a_star_is_added_once_and_missing_names_are_reported(session, debris) -> None:  # noqa: ANN001
    survey = find_survey(session, "Thureau+2014")
    assert add_members(session, survey, ["HD 1", "HD 3", "HD 99"]) == (1, ["HD 99"])
    assert add_members(session, survey, ["HD 3"]) == (0, [])


def test_the_table_can_be_cut_to_a_survey_or_a_list_of_names(session, debris) -> None:  # noqa: ANN001
    assert sorted(filtered_stars(session, survey="DEBRIS")["main_id"]) == ["HD 1", "HD 2"]
    assert list(filtered_stars(session, survey="Kennedy+2018")["main_id"]) == ["HD 2"]
    assert sorted(filtered_stars(session, name_list=["HD 3", "hd1", "nobody"])["main_id"]) == ["HD 1", "HD 3"]
    assert len(filtered_stars(session, name_list=[])) == 0
    with pytest.raises(UnknownSurveyError):
        filtered_stars(session, survey="Nobody+1999")
    ids, missing = resolve_names(session, ["HD 1", "nobody"])
    assert len(ids) == 1 and missing == ["nobody"]


def test_definitions_are_synced_parents_first_and_loops_are_refused(session) -> None:  # noqa: ANN001
    made = sync_surveys(
        session,
        [{"key": "Child+2020", "parent": "Whole", "bibcodes": ["a", "b"]}, {"key": "Whole", "alias": "W"}],
    )
    assert [s.key for s in made] == ["Whole", "Child+2020"]
    assert session.scalars(select(Survey).where(Survey.key == "Child+2020")).one().bibcodes == "a, b"
    with pytest.raises(ValueError):
        upsert_survey(session, "Whole", parent="Child+2020")  # a loop
    with pytest.raises(ValueError):
        upsert_survey(session, "X", parent="Missing")
    with pytest.raises(ValueError):
        sync_surveys(session, [{"key": "Orphan", "parent": "Nowhere"}])


def test_the_surveys_the_project_holds_get_their_stars(session) -> None:  # noqa: ANN001
    add_star(session, 1, "HD 105")  # a REASONS target
    sync_surveys(session)
    seeded = seed_members(session)
    assert seeded["Matra+2025"][0] >= 1
    rows = {row["key"]: row for row in list_surveys(session)}
    assert rows["Matra+2025"]["alias"] == "REASONS" and rows["Matra+2025"]["stars"] >= 1
    assert (
        rows["Matra+2025"]["unresolved"] == 73
    )  # the other 73 names of the table are kept, to fetch or match
    add_star(session, 2, "HD 142315")  # a REASONS label, spelled HD142315 in the table
    add_members(session, find_survey(session, "REASONS"), ["HD 142315"])
    assert {r["key"]: r for r in list_surveys(session)}["Matra+2025"]["unresolved"] == 72  # it now has a star
    assert rows["Cao+2023"]["stars"] == 0 and rows["Cao+2023"]["bibcodes"] == "2023RAA....23h5002C"
    assert rows["Eiroa+2013"]["alias"] == "DUNES"
    subsets = {key for key, row in rows.items() if row["parent"] == "Matthews+2010"}  # DEBRIS in parts
    assert subsets == {"Thureau+2014", "Sibthorpe+2018", "Lestrade+2025"}
