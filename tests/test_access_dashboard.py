"""The dashboard for a guest, a user and an administrator, and the administration page's logic."""

import pytest
from fastapi.testclient import TestClient
from test_api import InlineExecutor, add_star, nothing_found, resolver
from test_dashboard import LocalClient
from test_sed import GRID

from avalanchedb.api import create_app
from avalanchedb.auth import add_user
from avalanchedb.dashboard import batch, group, surveys_box
from avalanchedb.dashboard.app import page_name, render_star
from avalanchedb.dashboard.client import ApiError
from avalanchedb.dashboard.group_page import state_from
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import JobManager
from avalanchedb.surveys import add_members, upsert_survey

PASSWORD = "a long enough password"


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'access.sqlite'}")
    init_db(engine)
    factory = make_session_factory(engine)
    add_star(factory, 1, "HD 1", distance_pc=10.0)
    add_star(factory, 2, "HD 2", distance_pc=30.0)
    with factory() as session:
        add_members(session, upsert_survey(session, "Matra+2025", alias="REASONS"), ["HD 1"])
        add_user(session, "ana", PASSWORD, "user")
        add_user(session, "root", PASSWORD, "admin")
        session.commit()
    return factory


def visitor(factory, name: str | None = None) -> LocalClient:  # noqa: ANN001
    """A dashboard client for a guest (no name) or for someone who signed in."""
    app = create_app(
        factory,
        resolver=resolver,
        query=nothing_found,
        grid=GRID,
        jobs=JobManager(factory, InlineExecutor()),
        secret="k",
    )
    client = LocalClient(TestClient(app))
    if name:
        client.token = client.login(name, PASSWORD)["token"]
    return client


def test_the_role_follows_the_sign_in(factory) -> None:  # noqa: ANN001
    assert [visitor(factory, n).role() for n in (None, "ana", "root")] == ["guest", "user", "admin"]
    assert visitor(factory, "ana").me()["name"] == "ana"
    expired = visitor(factory)
    expired.token = "rubbish"
    assert expired.role() == "guest"  # a session that is no longer valid is a guest again
    with pytest.raises(ApiError, match="wrong"):
        visitor(factory).login("ana", "wrong password")


def test_only_an_administrator_sees_the_job_buttons(factory) -> None:  # noqa: ANN001
    for name, shown in [(None, False), ("ana", False), ("root", True)]:
        fetch_hidden = render_star(visitor(factory, name), "?star=HD 99")[3]
        assert fetch_hidden is (not shown), name
    assert visitor(factory, "root").start_job("fetch", "HD 7")["status"] == "done"
    with pytest.raises(ApiError, match="sign in"):
        visitor(factory).start_job("fetch", "HD 7")
    with pytest.raises(ApiError, match="admin role"):
        visitor(factory, "ana").start_job("fetch", "HD 7")
    with pytest.raises(ApiError, match="admin role"):
        visitor(factory, "ana").start_batch("fetch", ["HD 7"])


def test_a_guest_reads_only_surveys_and_a_user_filters_and_downloads(factory) -> None:  # noqa: ANN001
    guest, user = visitor(factory), visitor(factory, "ana")
    assert guest.stars({"survey": "REASONS"})["total"] == 1
    with pytest.raises(ApiError, match="predefined survey"):
        guest.stars({"min_distance_pc": "5"})
    with pytest.raises(ApiError, match="sign in"):
        guest.csv({"survey": "REASONS"})
    assert user.stars({"min_distance_pc": "20"})["total"] == 1
    assert user.csv({"survey": "REASONS"}).startswith("star_id,main_id")
    assert user.stars({"names": "hd2\nnobody"})["total"] == 1


def test_the_sample_page_sends_a_guest_only_the_survey() -> None:
    state = {
        "survey": "REASONS",
        "q": "tau",
        "sort": "lstar",
        "filters": [("lstar", "1", "2")],
        "names": "HD 1",
    }
    assert group.api_params({**state, "guest": True}) == {"survey": "REASONS", "sort": "lstar"}
    full = group.api_params({**state, "guest": False})
    assert full["survey"] == "REASONS" and full["q"] == "tau" and full["min_lstar"] == "1.0"
    assert full["names"] == "HD 1"
    assert group.api_params({"names": "HD 1, HD 2;HD 3\n"})["names"] == "HD 1\nHD 2\nHD 3"
    assert state_from({"guest": "guest"})["guest"] is True and state_from({"guest": "user"})["guest"] is False


def test_the_surveys_menu_lists_subsets_under_their_survey() -> None:
    surveys = [
        {"key": "DEBRIS", "alias": "DEBRIS", "name": "Herschel DEBRIS", "stars": 5, "parent": None},
        {"key": "Thureau+2014", "alias": None, "stars": 2, "parent": "DEBRIS", "bibcodes": "2014X"},
        {"key": "Matra+2025", "alias": "REASONS", "stars": 7, "parent": None},
    ]
    assert [o["label"] for o in surveys_box.options(surveys)] == [
        "DEBRIS (DEBRIS) - 5 stars",
        "- Thureau+2014 - 2 stars",
        "REASONS (Matra+2025) - 7 stars",
    ]
    assert surveys_box.default_key(surveys) == "Matra+2025"  # a guest starts on REASONS
    assert surveys_box.default_key(surveys[:2]) == "DEBRIS" and surveys_box.default_key([]) is None
    assert "part of DEBRIS" in surveys_box.description(surveys, "Thureau+2014")
    assert surveys_box.description(surveys, "none") == ""


def test_the_surveys_menu_has_new_surveys_that_have_no_stars_yet() -> None:
    surveys = [  # in the order of GET /surveys: by key, so a subset can come before its parent
        {"key": "Lestrade+2025", "alias": None, "stars": 0, "parent": "Matthews+2010"},
        {"key": "Marshall+2026", "alias": "Resolved", "stars": 0, "parent": None},
        {"key": "Matthews+2010", "alias": "DEBRIS", "stars": 0, "parent": None},
        {"key": "Zed+2000", "alias": None, "stars": 3, "parent": None},
    ]
    assert [o["label"] for o in surveys_box.options(surveys)] == [
        "Resolved (Marshall+2026) - 0 stars",
        "DEBRIS (Matthews+2010) - 0 stars",
        "- Lestrade+2025 - 0 stars",
        "Zed+2000 - 3 stars",
    ]
    assert surveys_box.default_key(surveys) == "Zed+2000"  # a guest never starts on an empty survey


def test_pages_have_their_own_addresses() -> None:
    assert [page_name(p) for p in (None, "/", "/sample", "/group", "/admin/", "/login", "/x")] == [
        "single", "single", "sample", "sample", "admin", "login", "single",
    ]  # fmt: skip


def test_the_administration_forms_work_through_the_api(factory) -> None:  # noqa: ANN001
    admin = visitor(factory, "root")
    kind, text = batch.save_survey(admin, "DEBRIS", "DEBRIS", "Herschel DEBRIS", "", None)
    assert kind == "ok" and "DEBRIS" in text
    kind, text = batch.save_survey(admin, "Thureau+2014", None, "A stars", "2014X, 2014Y", "DEBRIS")
    assert kind == "ok"
    assert batch.save_survey(admin, "", None, None, None, None)[0] == "error"
    assert batch.save_survey(admin, "X", None, None, None, "Nowhere")[0] == "error"
    kind, text = batch.add_survey_stars(admin, "Thureau+2014", "HD 2\nHD 99", "2014X")
    assert kind == "ok" and "Added 1 star" in text and "HD 99" in text
    assert batch.add_survey_stars(admin, None, "HD 2", None)[0] == "error"
    assert batch.add_survey_stars(admin, "DEBRIS", "", None)[0] == "error"
    # a new survey takes the stars in the box as it is saved; saving it again leaves its stars alone
    kind, text = batch.save_survey(admin, "New+2026", "Fresh", None, None, None, "HD 2\nHD 99", "2026X")
    assert kind == "ok" and "Added 1 star to New+2026" in text and "HD 99" in text
    kind, text = batch.save_survey(admin, "New+2026", "Fresh", None, None, None, "HD 1", None)
    assert kind == "ok" and "already existed" in text and "Added" not in text
    kind, text = batch.save_survey(admin, "Other+2026", "fresh", None, None, None, "HD 2", None)
    assert "already existed" in text  # an alias in use is a duplicate name too
    assert batch.names_from_survey(admin, "DEBRIS")[0] == "HD 2"  # the subset's star is in the whole
    kind, text, ids = batch.start_ingest(admin, "catalog", "twomass", "", "HD 1\nHD 2", "DEBRIS")
    assert kind == "ok" and len(ids) == 2
    assert batch.start_ingest(admin, "paper", None, "2014MNRAS.444.2665L", "HD 1", None)[0] == "ok"
    for bad in [
        ("paper", None, "", "HD 1", None),
        ("catalog", "twomass", "", "", None),
        (None, "x", "", "HD 1", None),
    ]:
        assert batch.start_ingest(admin, *bad)[0] == "error"
    assert batch.start_ingest(visitor(factory, "ana"), "catalog", "twomass", "", "HD 1", None)[0] == "error"
