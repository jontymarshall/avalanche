import pytest
from fastapi.testclient import TestClient
from test_api import InlineExecutor, add_star, nothing_found, resolver
from test_dashboard import LocalClient, UnreachableClient

from avalanchedb.api import create_app
from avalanchedb.dashboard import batch
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.jobs import JobManager


@pytest.fixture
def api(tmp_path) -> LocalClient:  # noqa: ANN001
    engine = make_engine(f"sqlite:///{tmp_path / 'batch.sqlite'}")
    init_db(engine)
    factory = make_session_factory(engine)
    add_star(factory, 1, "HD 1", distance_pc=10.0, moving_group="field")
    add_star(factory, 2, "HD 2", distance_pc=30.0, moving_group="beta Pic")
    app = create_app(
        factory, resolver=resolver, query=nothing_found, jobs=JobManager(factory, InlineExecutor())
    )
    client = LocalClient(TestClient(app))
    client.factory = factory  # for tests that add surveys
    return client


def job(status: str, name: str = "HD 1", **extra: str) -> dict:
    values = {
        "id": name,
        "action": "fit",
        "name": name,
        "status": status,
        "message": "",
        "progress": "",
        "star": None,
    }
    return {**values, **extra}


def test_names_are_split_cleaned_and_made_distinct() -> None:
    text = "HD 1\n  hd  1 ; HD 2,, \n\nq1 Eri"
    assert batch.parse_names(text) == ["HD 1", "HD 2", "q1 Eri"]
    assert batch.parse_names(None) == [] and batch.parse_names(" \n , ") == []


def test_cache_days_must_be_a_number_of_days_or_nothing() -> None:
    assert batch.age_from("7") == 7.0 and batch.age_from(" 0.5 ") == 0.5
    assert batch.age_from("") is None and batch.age_from("soon") is None and batch.age_from("-3") is None
    assert batch.age_from(None) is None


def test_a_batch_queues_the_known_stars_and_says_which_were_skipped(api) -> None:  # noqa: ANN001
    kind, text, ids = batch.start_batch(api, "refresh", "HD 1\nHD 2\nHD 99", "30")
    assert kind == "ok" and len(ids) == 2
    assert text.startswith("Queued 2 jobs.") and "Skipped 1 not in the database yet: HD 99" in text
    assert [j["name"] for j in batch.batch_jobs(api, ids)] == ["HD 1", "HD 2"]  # in the order queued


def test_a_batch_of_nothing_queued_is_an_error(api) -> None:  # noqa: ANN001
    kind, text, ids = batch.start_batch(api, "refresh", "HD 99", None)
    assert kind == "error" and ids == [] and "Skipped 1" in text


@pytest.mark.parametrize(
    ("action", "names", "words"),
    [
        (None, "HD 1", "Choose"),
        ("fit", " ", "at least one"),
        ("fit", "\n".join(f"S{i}" for i in range(501)), "too many"),
    ],
)
def test_a_bad_request_is_explained_without_calling_the_api(action, names, words) -> None:  # noqa: ANN001
    kind, text, ids = batch.start_batch(UnreachableClient(), action, names, None)
    assert kind == "error" and words in text and ids == []


def test_an_unreachable_api_is_reported(api) -> None:  # noqa: ANN001
    kind, text, ids = batch.start_batch(UnreachableClient(), "fit", "HD 1", None)
    assert kind == "error" and "cannot reach" in text and ids == []
    with pytest.raises(batch.ApiError):
        batch.batch_jobs(UnreachableClient(), ["x"])


def test_jobs_the_server_forgot_are_left_out(api) -> None:  # noqa: ANN001
    _kind, _text, ids = batch.start_batch(api, "fit", "HD 1", None)
    assert [j["id"] for j in batch.batch_jobs(api, [*ids, "gone"])] == ids
    assert batch.batch_jobs(api, []) == [] and batch.batch_jobs(api, None) == []


def test_summary_counts_each_state() -> None:
    jobs = [job("done"), job("done"), job("failed"), job("running"), job("queued"), job("queued")]
    assert batch.summary_text(jobs) == "6 jobs: 2 done, 1 failed, 1 running, 2 waiting"
    assert batch.summary_text([job("running")]) == "1 job: 1 running"
    assert batch.summary_text([]) == ""


def test_rows_put_unfinished_jobs_first_and_colour_the_rest() -> None:
    jobs = [
        job("done", "HD 1", message="22 catalogs: 22 matched", star="HD 1"),
        job("failed", "HD 2", message="StarNotFoundError: no"),
        job("queued", "HD 3"),
        job("running", "HD 4", progress="7 of 22 catalogs (allwise)"),
    ]
    rows = batch.job_rows(jobs)
    assert [r["Status"] for r in rows] == ["running", "waiting", "failed", "done"]
    assert (
        rows[0]["Details"] == "7 of 22 catalogs (allwise)" and rows[3]["Details"] == "22 catalogs: 22 matched"
    )
    assert [batch.row_class(r) for r in rows] == [None, None, "bad", "dim"]


def test_the_table_shows_a_limited_number_of_rows_and_says_how_many_more() -> None:
    jobs = [job("done", f"HD {i}") for i in range(batch.TABLE_ROWS + 3)]
    assert "…and 3 more." in str(batch.job_table(jobs))
    assert "No batch started yet." in str(batch.job_table([]))


def test_a_surveys_stars_fill_the_names_box(api) -> None:  # noqa: ANN001
    from avalanchedb.surveys import add_members, upsert_survey

    with api.factory() as session:
        add_members(session, upsert_survey(session, "Test+2026", alias="TEST"), ["HD 2"])
        upsert_survey(session, "Empty+2026")
        session.commit()
    names, message = batch.names_from_survey(api, "TEST")
    assert names == "HD 2" and message == "1 stars in TEST."
    assert batch.names_from_survey(api, "Empty+2026") == ("", "Empty+2026 has no stars in the database.")
    assert batch.names_from_survey(api, None) == ("", "Choose a survey.")
    assert batch.names_from_survey(api, "Nobody+1")[0] == ""
    assert batch.names_from_survey(UnreachableClient(), "TEST")[0] == ""
