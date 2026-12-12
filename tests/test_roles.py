"""Who may do what over the API: guest, user and admin (see `avalanchedb.auth`)."""

from concurrent.futures import Executor, Future

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from avalanchedb.api import create_app
from avalanchedb.auth import add_user, hash_token
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import JobManager
from avalanchedb.models import Alias, Star, User
from avalanchedb.surveys import add_members, upsert_survey

PASSWORD = "a long enough password"


class InlineExecutor(Executor):
    """Runs each job at once on the calling thread."""

    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001, ANN201
        future: Future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'roles.sqlite'}")
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        for oid, name in [(1, "HD 1"), (2, "HD 2")]:
            star = Star(simbad_oid=oid, main_id=name, ra_deg=float(oid), dec_deg=0.0, distance_pc=10.0 * oid)
            star.aliases = [Alias(name)]
            session.add(star)
        session.flush()
        survey = upsert_survey(session, "Matra+2025", alias="REASONS", bibcodes="2025A")
        add_members(session, survey, ["HD 1"], "2025A")
        add_user(session, "ana", PASSWORD, "user")
        add_user(session, "root", PASSWORD, "admin")
        session.commit()
    return factory


@pytest.fixture
def client(factory):  # noqa: ANN001, ANN201
    return TestClient(create_app(factory, jobs=JobManager(factory, InlineExecutor()), secret="k"))


def sign_in(client, name: str, password: str = PASSWORD) -> dict[str, str]:  # noqa: ANN001
    answer = client.post("/auth/login", json={"username": name, "password": password})
    assert answer.status_code == 200, answer.text
    return {"Authorization": f"Bearer {answer.json()['token']}"}


def test_signing_in_gives_a_token_and_the_role(client) -> None:  # noqa: ANN001
    answer = client.post("/auth/login", json={"username": "ana", "password": PASSWORD})
    assert answer.json()["role"] == "user" and answer.json()["name"] == "ana"
    assert client.get("/auth/me").json() == {"name": "guest", "role": "guest", "open": False}
    assert client.get("/auth/me", headers=sign_in(client, "root")).json()["role"] == "admin"


def test_wrong_passwords_are_refused_and_repeated_ones_wait(client) -> None:  # noqa: ANN001
    bad = {"username": "ana", "password": "nope nope nope"}
    assert [client.post("/auth/login", json=bad).status_code for _ in range(5)] == [401] * 5
    assert client.post("/auth/login", json=bad).status_code == 429
    assert client.post("/auth/login", json={"username": "ana", "password": PASSWORD}).status_code == 429
    assert client.post("/auth/login", json={"username": "root", "password": PASSWORD}).status_code == 200


def test_a_guest_sees_single_stars_and_only_the_predefined_surveys(client) -> None:  # noqa: ANN001
    assert client.get("/star/HD 1").status_code == 200
    surveys = client.get("/surveys").json()
    assert surveys[0]["key"] == "Matra+2025" and surveys[0]["stars"] == 1
    answer = client.get("/stars", params={"survey": "REASONS"})
    assert [row["main_id"] for row in answer.json()["stars"]] == ["HD 1"]
    points = client.get("/stars/points", params={"survey": "REASONS", "columns": "distance_pc"})
    assert points.status_code == 200
    for refused in (
        {},  # no survey
        {"survey": "REASONS", "min_distance_pc": 5},  # a filter of their own
        {"survey": "REASONS", "q": "HD"},
        {"survey": "REASONS", "names": "HD 2"},
    ):
        assert client.get("/stars", params=refused).status_code == 401, refused
    assert client.get("/stars.csv", params={"survey": "REASONS"}).status_code == 401
    assert client.get("/stars", params={"survey": "Nobody+1999"}).status_code == 422


def test_a_user_filters_freely_lists_names_and_downloads(client) -> None:  # noqa: ANN001
    headers = sign_in(client, "ana")
    assert client.get("/stars", params={"min_distance_pc": 15}, headers=headers).json()["total"] == 1
    listed = client.get("/stars", params={"names": "HD 2; hd1; nobody"}, headers=headers).json()
    assert sorted(row["main_id"] for row in listed["stars"]) == ["HD 1", "HD 2"]
    assert client.get("/stars.csv", params={"survey": "REASONS"}, headers=headers).status_code == 200


def test_only_an_admin_runs_jobs_and_edits_surveys(client) -> None:  # noqa: ANN001
    user, admin = sign_in(client, "ana"), sign_in(client, "root")
    job = {"action": "fetch", "name": "HD 7"}
    assert client.post("/jobs", json=job).status_code == 401  # a guest is asked to sign in
    assert client.post("/jobs", json=job, headers=user).status_code == 403  # a user is refused
    assert client.get("/jobs", headers=user).status_code == 403
    batch = {"action": "fit", "names": ["HD 1"]}
    assert client.post("/jobs/batch", json=batch, headers=user).status_code == 403
    assert client.post("/surveys", json={"key": "New+2026"}, headers=user).status_code == 403
    child = {"key": "New+2026", "parent": "Matra+2025"}
    assert client.post("/surveys", json=child, headers=admin).status_code == 200
    members = {"names": ["HD 2", "HD 9"]}
    added = client.post("/surveys/new+2026/members", json=members, headers=admin).json()
    assert added == {"added": 1, "missing": ["HD 9"]}
    assert client.post("/surveys", json={"key": "X", "parent": "Missing"}, headers=admin).status_code == 422
    assert client.get("/jobs", headers=admin).status_code == 200


def test_a_bad_or_disabled_session_is_refused_at_once(client, factory) -> None:  # noqa: ANN001
    headers = sign_in(client, "ana")
    assert client.get("/stars.csv", headers=headers).status_code == 200
    assert client.get("/stars.csv", headers={"Authorization": "Bearer rubbish"}).status_code == 401
    with factory() as session:
        session.scalars(select(User).where(User.username == "ana")).one().disabled = True
        session.commit()
    assert client.get("/stars.csv", headers=headers).status_code == 401


def test_api_tokens_are_admins_and_an_unconfigured_api_is_open(factory, tmp_path) -> None:  # noqa: ANN001
    manager = JobManager(factory, InlineExecutor())
    token_client = TestClient(create_app(factory, jobs=manager, tokens={hash_token("t"): "bot"}))
    assert token_client.get("/auth/me", headers={"Authorization": "Bearer t"}).json()["role"] == "admin"
    engine = make_engine(f"sqlite:///{tmp_path / 'open.sqlite'}")
    init_db(engine)
    empty = make_session_factory(engine)
    open_client = TestClient(create_app(empty, jobs=JobManager(empty, InlineExecutor())))
    assert open_client.get("/auth/me").json() == {"name": "anonymous", "role": "admin", "open": True}
    assert open_client.get("/stars.csv").status_code == 200
