"""The ingest job: take one catalog or one paper for a list of stars (see `stardb.work`)."""

from concurrent.futures import Executor, Future

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from stardb.api import create_app
from stardb.auth import add_user
from stardb.db import init_db, make_engine, make_session_factory
from stardb.ingest.simbad import SimbadStar
from stardb.jobs import JobManager
from stardb.models import Alias, Star
from stardb.surveys import find_survey, survey_star_ids, upsert_survey
from stardb.work import make_work

PASSWORD = "a long enough password"


class InlineExecutor(Executor):
    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001, ANN201
        future: Future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


def tau_ceti(name: str) -> SimbadStar:
    return SimbadStar(10700, "* tau Cet", 26.0, -15.9, "PM*", "G8V", ("* tau Cet", "HD 10700", "tau Cet"))


def nothing_found(catalog, ra, dec):  # noqa: ANN001, ANN201
    return None


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'ingest.sqlite'}")
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        star = Star(simbad_oid=10700, main_id="* tau Cet", ra_deg=26.0, dec_deg=-15.9)
        star.aliases = [Alias("* tau Cet"), Alias("HD 10700"), Alias("tau Cet")]
        session.add(star)
        upsert_survey(session, "Lawler+2014", bibcodes="2014MNRAS.444.2665L")
        add_user(session, "root", PASSWORD, "admin")
        session.commit()
    return factory


def run(factory, source: str | None, survey: str | None = None):  # noqa: ANN001, ANN201
    work = make_work(
        "ingest",
        "HD 10700",
        None,
        source,
        survey,
        resolver=tau_ceti,
        query=nothing_found,
        grid=lambda: object(),
    )
    with factory() as session:
        return work(session, lambda text: None)


def test_a_paper_is_ingested_for_a_star_and_the_star_joins_the_survey(factory) -> None:  # noqa: ANN001
    result, main_id = run(factory, "paper:2014MNRAS.444.2665L", "Lawler+2014")
    assert main_id == "* tau Cet" and "values stored" in result and "added to Lawler+2014" in result
    with factory() as session:
        star = session.scalars(select(Star)).one()
        assert star.disks and star.disks[0].observations  # the resolved belt
        assert len(survey_star_ids(session, find_survey(session, "Lawler+2014"))) == 1


def test_a_catalog_is_ingested_for_a_star(factory) -> None:  # noqa: ANN001
    result, main_id = run(factory, "catalog:twomass")
    assert main_id == "* tau Cet" and result.startswith("2MASS")


def test_a_bad_source_or_survey_is_an_error(factory) -> None:  # noqa: ANN001
    for source, survey in [
        (None, None),
        ("catalog:nonsense", None),
        ("paper:2014MNRAS.444.2665L", "Nobody+1"),
    ]:
        with pytest.raises(ValueError):
            run(factory, source, survey)


def test_the_ingest_endpoint_queues_a_job_per_star_for_admins_only(factory) -> None:  # noqa: ANN001
    app = create_app(
        factory,
        resolver=tau_ceti,
        query=nothing_found,
        grid=lambda: object(),
        jobs=JobManager(factory, InlineExecutor()),
        secret="k",
    )
    client = TestClient(app)
    body = {"kind": "paper", "source": "2014MNRAS.444.2665L", "names": ["HD 10700", "hd10700", "tau Cet"]}
    assert client.post("/ingest", json=body).status_code == 401  # a guest
    token = client.post("/auth/login", json={"username": "root", "password": PASSWORD}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    queued = client.post("/ingest", json={**body, "survey": "Lawler+2014"}, headers=headers)
    assert queued.status_code == 202 and len(queued.json()["jobs"]) == 2  # HD 10700 and hd10700 are one name
    job = queued.json()["jobs"][0]
    assert job["action"] == "ingest" and job["source"] == "paper:2014MNRAS.444.2665L"
    assert job["status"] == "done" and job["survey"] == "Lawler+2014"
    for refused in (
        {**body, "kind": "catalog", "source": "no_such_catalog"},
        {**body, "survey": "Nobody+1999"},
        {**body, "names": []},
    ):
        assert client.post("/ingest", json=refused, headers=headers).status_code == 422
    sources = client.get("/ingest/sources", headers=headers).json()
    assert "twomass" in {c["key"] for c in sources["catalogs"]}
    assert "2014MNRAS.444.2665L" in {p["key"] for p in sources["papers"]}
