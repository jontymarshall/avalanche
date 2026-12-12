from concurrent.futures import Executor, Future

import pytest
from fastapi.testclient import TestClient

from avalanchedb.api import create_app
from avalanchedb.auth import hash_token
from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError
from avalanchedb.jobs import JobManager
from avalanchedb.models import Alias, Disk, Measurement, Photometry, Star


class InlineExecutor(Executor):
    """Runs each job at once on the calling thread, so tests need no waiting."""

    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001, ANN201
        future: Future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


class DeferredExecutor(Executor):
    """Holds jobs until `run_all`, to look at jobs that are still queued."""

    def __init__(self) -> None:
        self.pending: list = []

    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001, ANN201
        self.pending.append((fn, args, kwargs))
        return Future()

    def run_all(self) -> None:
        for fn, args, kwargs in self.pending:
            fn(*args, **kwargs)
        self.pending.clear()


def simbad_star() -> SimbadStar:
    return SimbadStar(7, "HD 7", 10.0, -20.0, "Star", "G0", ("HD 7", "HIP 7"))


def resolver(name: str) -> SimbadStar:
    if name.lower().startswith("nosuch"):
        raise StarNotFoundError(name)
    return simbad_star()


def nothing_found(catalog, ra, dec):  # noqa: ANN001, ANN201
    return None  # every catalog reports no match


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'api.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def client(factory):  # noqa: ANN001, ANN201
    app = create_app(
        factory,
        resolver=resolver,
        query=nothing_found,
        grid=lambda: object(),  # never used: the stars here have no distance
        jobs=JobManager(factory, InlineExecutor()),
    )
    return TestClient(app)


def add_star(factory, oid: int, name: str, **values) -> int:  # noqa: ANN001
    with factory() as session:
        star = Star(simbad_oid=oid, main_id=name, ra_deg=1.0, dec_deg=2.0, **values)
        star.aliases = [Alias(name)]
        session.add(star)
        session.commit()
        return star.id


def test_health_counts_the_stars(client, factory) -> None:  # noqa: ANN001
    assert client.get("/health").json() == {
        "status": "ok", "stars": 0, "writes": "open", "queued_jobs": 0, "oldest_queued_seconds": None,
    }  # fmt: skip
    add_star(factory, 1, "HD 1")
    assert client.get("/health").json()["stars"] == 1


def test_unknown_star_is_404_with_a_hint(client) -> None:  # noqa: ANN001
    response = client.get("/star/HD 99")
    assert response.status_code == 404 and "POST /jobs" in response.json()["detail"]


def test_a_get_never_starts_a_job(client) -> None:  # noqa: ANN001
    assert client.get("/star/HD 7", params={"fetch": "true"}).status_code == 404
    assert client.get("/jobs").json() == []


def test_a_fetch_job_stores_the_star(client) -> None:  # noqa: ANN001
    response = client.post("/jobs", json={"action": "fetch", "name": "HD 7"})
    assert response.status_code == 202
    job = client.get(f"/jobs/{response.json()['id']}").json()
    assert (job["status"], job["action"], job["star"]) == ("done", "fetch", "HD 7")

    detail = client.get("/star/hip  7")  # any stored name, case and spacing ignored
    assert detail.status_code == 200
    body = detail.json()
    assert body["star"]["main_id"] == "HD 7" and "HIP 7" in body["aliases"]
    assert body["catalog_fetches"] and all(f["status"] == "no_match" for f in body["catalog_fetches"])
    assert set(body) >= {"photometry", "measurements", "disks", "stellar_fit", "sed_fits"}


def test_detail_has_photometry_measurements_and_disks(client, factory) -> None:  # noqa: ANN001
    star_id = add_star(factory, 3, "HD 3")
    with factory() as session:
        star = session.get(Star, star_id)
        star.photometry.append(Photometry(band="W3", wavelength_um=11.6, flux_jy=0.1, catalog="allwise"))
        star.measurements.append(Measurement(parameter="teff", value=5800.0, catalog="gaia_dr3"))
        star.disks.append(Disk(component="cold", method="literature", is_primary=True, dust_mass_mearth=0.02))
        session.commit()
    body = client.get("/star/HD 3").json()
    assert body["photometry"][0]["band"] == "W3" and body["photometry"][0]["flux_jy"] == 0.1
    assert body["measurements"][0]["parameter"] == "teff"
    assert body["disks"][0]["dust_mass_mearth"] == 0.02 and body["disks"][0]["observations"] == []
    assert "id" not in body["photometry"][0] and "star_id" not in body["photometry"][0]


def test_a_failed_job_reports_why(client) -> None:  # noqa: ANN001
    response = client.post("/jobs", json={"action": "fetch", "name": "nosuch star"})
    assert response.status_code == 202
    job = client.get(f"/jobs/{response.json()['id']}").json()
    assert job["status"] == "failed" and "StarNotFoundError" in job["message"]


def test_refresh_and_fit_need_a_stored_star(client) -> None:  # noqa: ANN001
    for action in ("refresh", "fit"):
        assert client.post("/jobs", json={"action": action, "name": "HD 7"}).status_code == 404
    assert client.post("/jobs", json={"action": "bogus", "name": "HD 7"}).status_code == 422
    assert client.post("/jobs", json={"action": "fetch", "name": "  "}).status_code == 422


def test_refresh_and_fit_jobs_run_on_a_stored_star(client) -> None:  # noqa: ANN001
    client.post("/jobs", json={"action": "fetch", "name": "HD 7"})
    refresh = client.post("/jobs", json={"action": "refresh", "name": "hd 7"}).json()
    assert client.get(f"/jobs/{refresh['id']}").json()["status"] == "done"
    fit = client.post("/jobs", json={"action": "fit", "name": "HD 7"}).json()
    done = client.get(f"/jobs/{fit['id']}").json()
    assert done["status"] == "done" and "star no_distance" in done["message"]  # no parallax in this test


def test_the_same_job_is_not_started_twice(factory) -> None:  # noqa: ANN001
    executor = DeferredExecutor()
    client = TestClient(
        create_app(factory, resolver=resolver, query=nothing_found, jobs=JobManager(factory, executor))
    )
    first = client.post("/jobs", json={"action": "fetch", "name": "HD 7"}).json()
    second = client.post("/jobs", json={"action": "fetch", "name": "hd  7"}).json()
    assert first["id"] == second["id"] and first["status"] == "queued"
    assert len(executor.pending) == 1
    executor.run_all()
    assert client.get(f"/jobs/{first['id']}").json()["status"] == "done"
    third = client.post("/jobs", json={"action": "fetch", "name": "HD 7"}).json()  # finished: a new job
    assert third["id"] != first["id"]
    assert [j["id"] for j in client.get("/jobs").json()][:2] == [third["id"], first["id"]]


def test_unknown_job_is_404(client) -> None:  # noqa: ANN001
    assert client.get("/jobs/nope").status_code == 404


@pytest.fixture
def three_stars(factory):  # noqa: ANN001, ANN201
    add_star(factory, 1, "HD 1", distance_pc=10.0, lstar=1.0, moving_group="field", spectral_type="G0V")
    add_star(factory, 2, "HD 2", distance_pc=30.0, lstar=5.0, moving_group="beta Pic")
    add_star(factory, 3, "HD 3", distance_pc=20.0)
    return factory


def names(response) -> list[str]:  # noqa: ANN001
    return [row["main_id"] for row in response.json()["stars"]]


def test_stars_list_filters_sorts_and_pages(client, three_stars) -> None:  # noqa: ANN001
    everything = client.get("/stars", params={"sort": "distance_pc"})
    assert everything.json()["total"] == 3 and names(everything) == ["HD 1", "HD 3", "HD 2"]
    assert names(client.get("/stars", params={"sort": "distance_pc", "desc": "true"})) == [
        "HD 2",
        "HD 3",
        "HD 1",
    ]
    assert names(client.get("/stars", params={"min_distance_pc": 15, "sort": "distance_pc"})) == [
        "HD 3",
        "HD 2",
    ]
    assert names(client.get("/stars", params={"max_distance_pc": 25, "sort": "distance_pc"})) == [
        "HD 1",
        "HD 3",
    ]
    assert names(client.get("/stars", params={"min_lstar": 0.5})) == ["HD 1", "HD 2"]  # HD 3 has no lstar
    assert names(client.get("/stars", params={"moving_group": "beta Pic"})) == ["HD 2"]
    assert names(client.get("/stars", params={"q": "hd 3"})) == ["HD 3"]

    page = client.get("/stars", params={"sort": "distance_pc", "limit": 1, "offset": 1}).json()
    assert (page["total"], page["offset"], page["limit"]) == (3, 1, 1) and names(
        client.get("/stars", params={"sort": "distance_pc", "limit": 1, "offset": 1})
    ) == ["HD 3"]


def test_missing_values_are_json_null(client, three_stars) -> None:  # noqa: ANN001
    rows = {row["main_id"]: row for row in client.get("/stars").json()["stars"]}
    assert rows["HD 3"]["lstar"] is None and rows["HD 1"]["lstar"] == 1.0
    assert rows["HD 1"]["star_id"] > 0


def test_stars_rejects_unknown_columns_and_bad_numbers(client, three_stars) -> None:  # noqa: ANN001
    assert client.get("/stars", params={"min_nonsense": 1}).status_code == 422
    assert client.get("/stars", params={"sort": "nonsense"}).status_code == 422
    assert client.get("/stars", params={"min_distance_pc": "far"}).status_code == 422
    assert client.get("/stars", params={"limit": 0}).status_code == 422


def test_columns_lists_what_can_be_filtered(client, three_stars) -> None:  # noqa: ANN001
    columns = client.get("/stars/columns").json()
    assert {"star_id", "main_id", "distance_pc", "lstar"} <= set(columns)


def test_jobs_also_run_on_a_real_worker_thread(factory) -> None:  # noqa: ANN001
    import time

    manager = JobManager(factory)
    client = TestClient(create_app(factory, resolver=resolver, query=nothing_found, jobs=manager))
    job = client.post("/jobs", json={"action": "fetch", "name": "HD 7"}).json()
    for _ in range(100):
        state = client.get(f"/jobs/{job['id']}").json()
        if state["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    manager.shutdown()
    assert state["status"] == "done" and client.get("/star/HD 7").status_code == 200


def test_sed_endpoint_needs_a_stellar_fit(client, factory) -> None:  # noqa: ANN001
    assert client.get("/sed/HD 8").status_code == 404  # not stored
    add_star(factory, 8, "HD 8")
    response = client.get("/sed/HD 8")
    assert response.status_code == 404 and "action 'fit'" in response.json()["detail"]


# --- group table: columns, presence filter, points, CSV, schema ---


def test_stars_can_be_cut_down_to_some_columns(client, three_stars) -> None:  # noqa: ANN001
    rows = client.get("/stars", params={"columns": "distance_pc,lstar", "sort": "distance_pc"}).json()[
        "stars"
    ]
    assert list(rows[0]) == ["star_id", "main_id", "distance_pc", "lstar"]
    assert client.get("/stars", params={"columns": "nonsense"}).status_code == 422


def test_has_filter_keeps_stars_with_a_value(client, three_stars) -> None:  # noqa: ANN001
    assert names(client.get("/stars", params={"has_lstar": "true", "sort": "lstar"})) == ["HD 1", "HD 2"]
    assert names(client.get("/stars", params={"has_lstar": "false", "sort": "main_id"})) == [
        "HD 1",
        "HD 2",
        "HD 3",
    ]
    assert client.get("/stars", params={"has_nonsense": "true"}).status_code == 422


def test_points_come_as_one_list_per_column(client, three_stars) -> None:  # noqa: ANN001
    data = client.get("/stars/points", params={"columns": "distance_pc,lstar", "sort": "distance_pc"}).json()
    assert data["main_id"] == ["HD 1", "HD 3", "HD 2"] and data["distance_pc"] == [10.0, 20.0, 30.0]
    assert data["lstar"] == [1.0, None, 5.0]
    filtered = client.get("/stars/points", params={"columns": "lstar", "min_distance_pc": 15}).json()
    assert sorted(filtered["main_id"]) == ["HD 2", "HD 3"]
    assert client.get("/stars/points").status_code == 422  # the columns are required
    assert client.get("/stars/points", params={"columns": "nonsense"}).status_code == 422


def test_csv_export_has_every_match_and_the_chosen_columns(client, three_stars) -> None:  # noqa: ANN001
    response = client.get(
        "/stars.csv", params={"columns": "distance_pc", "max_distance_pc": 25, "sort": "distance_pc"}
    )
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = response.text.strip().splitlines()
    assert lines[0] == "star_id,main_id,distance_pc" and [line.split(",")[1] for line in lines[1:]] == [
        "HD 1",
        "HD 3",
    ]
    assert client.get("/stars.csv", params={"columns": "nonsense"}).status_code == 422
    assert len(client.get("/stars.csv").text.strip().splitlines()) == 4  # all columns, all three stars


def test_schema_gives_kind_and_origin(client, three_stars) -> None:  # noqa: ANN001
    schema = {c["name"]: c for c in client.get("/stars/schema").json()}
    assert schema["distance_pc"] == {"name": "distance_pc", "kind": "number", "origin": "star"}
    assert schema["moving_group"]["kind"] == "text" and schema["main_id"]["kind"] == "text"
    assert schema["disk_dust_mass_mearth"]["origin"] == "disk"


def test_schema_calls_numbers_numbers_even_when_some_stars_have_none(client, factory) -> None:  # noqa: ANN001
    from avalanchedb.models import DiskObservation

    star_id = add_star(factory, 1, "HD 1")
    add_star(factory, 2, "HD 2")  # no disk at all
    with factory() as session:
        disk = Disk(component="cold", method="literature", is_primary=True)
        disk.observations.append(
            DiskObservation(regime="mm", instrument="ALMA", source="reasons", radius_au=100.0, width_au=70.0)
        )
        star = session.get(Star, star_id)
        star.disks.append(disk)
        session.commit()
    schema = {c["name"]: c["kind"] for c in client.get("/stars/schema").json()}
    assert schema["disk_mm_radius_au"] == "number" and schema["disk_mm_width_au"] == "number"
    assert schema["disk_mm_instrument"] == "text" and schema["disk_component"] == "text"


# --- batches, summaries and the cache through the API ---


def counting_client(factory):  # noqa: ANN001, ANN201
    asked: list[str] = []

    def counting(catalog, ra, dec):  # noqa: ANN001, ANN202
        asked.append(catalog.key)
        return None

    app = create_app(factory, resolver=resolver, query=counting, jobs=JobManager(factory, InlineExecutor()))
    return TestClient(app), asked


def test_fetch_job_reports_how_the_catalogs_went(client) -> None:  # noqa: ANN001
    job = client.post("/jobs", json={"action": "fetch", "name": "HD 7"}).json()
    done = client.get(f"/jobs/{job['id']}").json()
    assert done["status"] == "done" and done["message"].endswith(
        " catalogs: " + done["message"].split(": ")[1]
    )
    assert "no match" in done["message"] and done["progress"] == ""


def test_batch_fetch_queues_one_job_per_distinct_name(client) -> None:  # noqa: ANN001
    response = client.post("/jobs/batch", json={"action": "fetch", "names": ["HD 7", " hd 7 ", "HD 8", ""]})
    assert response.status_code == 202
    body = response.json()
    assert [j["name"] for j in body["jobs"]] == ["HD 7", "HD 8"] and body["skipped"] == []
    # the fake resolver gives every name the same star, so the second job finds it already stored
    assert all(client.get(f"/jobs/{j['id']}").json()["status"] == "done" for j in body["jobs"])


def test_batch_refresh_and_fit_skip_stars_that_are_not_stored(client) -> None:  # noqa: ANN001
    client.post("/jobs", json={"action": "fetch", "name": "HD 7"})
    for action in ("refresh", "fit"):
        body = client.post("/jobs/batch", json={"action": action, "names": ["HD 7", "HD 404"]}).json()
        assert [j["name"] for j in body["jobs"]] == ["HD 7"] and body["skipped"] == ["HD 404"]


def test_batches_must_have_names_and_stay_within_the_limit(client) -> None:  # noqa: ANN001
    assert client.post("/jobs/batch", json={"action": "fetch", "names": []}).status_code == 422
    assert client.post("/jobs/batch", json={"action": "fetch", "names": [" "]}).status_code == 422
    too_many = [f"HD {n}" for n in range(501)]
    assert client.post("/jobs/batch", json={"action": "fetch", "names": too_many}).status_code == 422
    assert client.post("/jobs/batch", json={"action": "bogus", "names": ["HD 7"]}).status_code == 422


def test_a_single_refresh_queries_everything_but_a_batch_refresh_uses_the_cache(factory) -> None:  # noqa: ANN001
    client, asked = counting_client(factory)
    client.post("/jobs", json={"action": "fetch", "name": "HD 7"})
    first = len(asked)
    assert first > 0
    client.post("/jobs", json={"action": "refresh", "name": "HD 7"})
    assert len(asked) == 2 * first  # the refresh button queries every catalog again
    client.post("/jobs/batch", json={"action": "refresh", "names": ["HD 7"]})
    assert len(asked) == 2 * first  # a batch keeps the catalogs fetched within the cache lifetime
    client.post("/jobs/batch", json={"action": "refresh", "names": ["HD 7"], "max_age_days": 0})
    assert len(asked) == 3 * first  # an age of 0 days is "everything is stale"
    client.post("/jobs", json={"action": "refresh", "name": "HD 7", "max_age_days": 30})
    assert len(asked) == 3 * first  # a single refresh can ask for the cache too


TOKEN = "s3cret-token-for-tests"


@pytest.fixture
def locked(factory):  # noqa: ANN001, ANN201
    """An API where only the holder of TOKEN ('ana') may start jobs."""
    app = create_app(
        factory,
        resolver=resolver,
        query=nothing_found,
        jobs=JobManager(factory, InlineExecutor()),
        tokens={hash_token(TOKEN): "ana"},
    )
    return TestClient(app)


def test_starting_jobs_needs_a_valid_token(locked) -> None:  # noqa: ANN001
    body = {"action": "fetch", "name": "HD 7"}
    assert locked.post("/jobs", json=body).status_code == 401
    assert locked.post("/jobs", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert locked.post("/jobs", json=body, headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401
    refused = locked.post("/jobs/batch", json={"action": "fetch", "names": ["HD 7"]})
    assert refused.status_code == 401 and refused.headers["WWW-Authenticate"] == "Bearer"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert locked.post("/jobs", json=body, headers=headers).status_code == 202
    batch = locked.post("/jobs/batch", json={"action": "fetch", "names": ["HD 7"]}, headers=headers)
    assert batch.status_code == 202
    assert locked.get("/jobs", headers=headers).status_code == 200


def test_a_guest_may_look_up_stars_but_not_list_or_download_them(locked) -> None:  # noqa: ANN001
    assert locked.get("/health").json()["writes"] == "login"
    for path in ("/stars/columns", "/stars/schema", "/surveys", "/auth/me"):
        assert locked.get(path).status_code == 200
    assert locked.get("/stars").status_code == 401  # no survey: a guest cannot list the table
    assert locked.get("/stars.csv").status_code == 401
    assert locked.get("/jobs").status_code == 401


def test_names_are_checked_before_anything_is_queued(client) -> None:  # noqa: ANN001
    for bad in ("x" * 101, "HD 7\nHD 8", "HD\x00 7"):
        assert client.post("/jobs", json={"action": "fetch", "name": bad}).status_code == 422
    batch = client.post("/jobs/batch", json={"action": "fetch", "names": ["HD 7", "y" * 200]})
    assert batch.status_code == 422 and client.get("/jobs").json() == []
