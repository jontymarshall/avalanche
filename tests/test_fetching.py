import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from astropy.table import Table
from sqlalchemy import select
from test_services import GAIA, HIP, make_resolver

from avalanchedb.catalogs import Catalog, ColumnMapping, load_catalogs
from avalanchedb.ingest import vizier
from avalanchedb.ingest.vizier import fetch_all_catalogs
from avalanchedb.models import CatalogFetch, Star
from avalanchedb.services import (
    cache_days,
    fetch_summary,
    fresh_catalog_keys,
    get_or_fetch_star,
    refresh_star,
)


def make_catalog(key: str) -> Catalog:
    return Catalog(
        key=key, name=key, vizier_id=f"V/{key}", bibcode="B", match_radius_arcsec=3.0,
        columns=[
            ColumnMapping(
                column="Plx", error_column="e", parameter="parallax", unit="mas", kind="measurement"
            )
        ],
    )  # fmt: skip


def one_row(*_args) -> Table:
    return Table({"_r": [0.1], "Plx": [10.0], "e": [1.0]})


def new_star(session) -> Star:  # noqa: ANN001
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=10.0, dec_deg=-20.0)
    session.add(star)
    session.flush()
    return star


# --- catalogs are queried at the same time, and stored one at a time ---


def test_catalogs_are_queried_concurrently(session) -> None:  # noqa: ANN001
    catalogs = [make_catalog(key) for key in ("a", "b", "c")]
    barrier = threading.Barrier(3, timeout=5)  # passes only when all three queries are in flight together
    threads: set[str] = set()

    def query(catalog, ra, dec):  # noqa: ANN001, ANN202
        threads.add(threading.current_thread().name)
        barrier.wait()
        return one_row()

    fetches = fetch_all_catalogs(session, new_star(session), catalogs, query=query, workers=3)
    assert [f.catalog for f in fetches] == ["a", "b", "c"] and {f.status for f in fetches} == {"matched"}
    assert all(name.startswith("avalanchedb-fetch") for name in threads) and len(threads) == 3


def test_one_worker_runs_in_the_calling_thread_in_order(session) -> None:  # noqa: ANN001
    seen: list[tuple[str, str]] = []

    def query(catalog, ra, dec):  # noqa: ANN001, ANN202
        seen.append((catalog.key, threading.current_thread().name))
        return one_row()

    fetch_all_catalogs(
        session, new_star(session), [make_catalog("a"), make_catalog("b")], query=query, workers=1
    )
    assert seen == [("a", threading.current_thread().name), ("b", threading.current_thread().name)]


def test_a_failing_catalog_does_not_stop_the_others_and_progress_counts_each(session) -> None:  # noqa: ANN001
    catalogs = [make_catalog(key) for key in ("a", "bad", "c")]

    def query(catalog, ra, dec):  # noqa: ANN001, ANN202
        if catalog.key == "bad":
            raise ConnectionError("down")
        return one_row()

    steps: list[tuple[int, int, str]] = []
    fetches = fetch_all_catalogs(
        session, new_star(session), catalogs, query=query, workers=3, attempts=1,
        progress=lambda done, total, key: steps.append((done, total, key)),
    )  # fmt: skip
    assert {f.catalog: f.status for f in fetches} == {"a": "matched", "bad": "error", "c": "matched"}
    assert [done for done, _total, _key in steps] == [1, 2, 3] and {total for _d, total, _k in steps} == {3}
    assert {key for _d, _t, key in steps} == {"a", "bad", "c"}
    assert len(session.scalars(select(CatalogFetch)).all()) == 3  # one row each, stored on this thread


def test_catalogs_without_columns_are_skipped(session) -> None:  # noqa: ANN001
    placeholder = Catalog(
        key="p", name="p", vizier_id="V/p", bibcode="B", match_radius_arcsec=3.0, columns=[]
    )
    assert fetch_all_catalogs(session, new_star(session), [placeholder], query=one_row) == []


# --- every request goes through its service's limiter ---


class RecordingLimiter:
    def __init__(self, log: list[str], key: str) -> None:
        self.log, self.key = log, key

    @contextmanager
    def slot(self):  # noqa: ANN201
        self.log.append(self.key)
        yield


def test_vizier_requests_use_the_limiter_of_their_mirror(monkeypatch) -> None:  # noqa: ANN001
    log: list[str] = []
    monkeypatch.setattr(vizier, "limiter", lambda key: RecordingLimiter(log, key))
    monkeypatch.setenv("AVALANCHEDB_VIZIER_SERVER", "down.example, up.example")

    def action(server: str):  # noqa: ANN202
        if server == "down.example":
            raise TimeoutError("no route")
        return "answer"

    assert vizier._on_each_server(action) == "answer"
    assert log == ["vizier:down.example", "vizier:up.example"]  # each mirror is limited on its own


def test_tap_requests_use_the_limiter_of_their_archive(monkeypatch) -> None:  # noqa: ANN001
    import pyvo

    log: list[str] = []
    monkeypatch.setattr(vizier, "limiter", lambda key: RecordingLimiter(log, key))

    class FakeResult:
        def to_table(self) -> Table:
            return Table({"ra": [10.0], "dec": [-20.0], "pmra": [0.0], "pmdec": [0.0], "source_id": [1]})

    class FakeService:
        def __init__(self, url: str) -> None:
            self.url = url

        def run_sync(self, adql: str, maxrec: int) -> FakeResult:
            return FakeResult()

    monkeypatch.setattr(pyvo.dal, "TAPService", FakeService)
    gaia = next(c for c in load_catalogs() if c.key == "gaia_dr3")
    assert vizier._run_tap_query(gaia, 10.0, -20.0) is not None
    assert log == ["tap:gea.esac.esa.int"]


def test_simbad_requests_use_the_simbad_limiter(monkeypatch) -> None:  # noqa: ANN001
    from astroquery import simbad as astroquery_simbad

    from avalanchedb.ingest import simbad

    log: list[str] = []
    monkeypatch.setattr(simbad, "limiter", lambda key: RecordingLimiter(log, key))

    class FakeSimbad:
        server = ""

        def query_tap(self, adql: str) -> str:
            return "table"

    monkeypatch.setattr(astroquery_simbad, "Simbad", FakeSimbad)
    assert simbad._run_tap_query("SELECT 1") == "table" and log == ["simbad"]


# --- progress text, summaries and the cache ---


def test_a_new_star_reports_progress_in_text(session) -> None:  # noqa: ANN001
    lines: list[str] = []
    get_or_fetch_star(
        session,
        "HD 1",
        resolver=make_resolver([]),
        query=one_row,
        catalogs=[GAIA, HIP],
        progress=lines.append,
    )
    assert lines[0] == "resolving the name in SIMBAD"
    assert (
        lines[-1] == "2 of 2 catalogs (hipparcos)" and "1 of 2 catalogs (gaia_dr3)" in lines
    )  # Gaia goes first


def test_fetch_summary_counts_the_configured_catalogs_only(session) -> None:  # noqa: ANN001
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=one_row, catalogs=[GAIA, HIP])
    star.fetches.append(
        CatalogFetch(catalog="paper_2018MNRAS.475.3046S", status="matched")
    )  # a paper, not a catalog
    assert fetch_summary(star) == "2 catalogs: 2 matched"
    assert fetch_summary(Star(simbad_oid=9, main_id="HD 9", ra_deg=0.0, dec_deg=0.0)) == "no catalogs fetched"


def age_fetches(session, star: Star, days: dict[str, float]) -> None:  # noqa: ANN001
    for fetch in session.scalars(select(CatalogFetch).where(CatalogFetch.star_id == star.id)):
        if fetch.catalog in days:
            fetch.fetched_at = datetime.now(UTC) - timedelta(days=days[fetch.catalog])
    session.flush()


def test_only_recent_fetches_that_did_not_fail_are_fresh(session) -> None:  # noqa: ANN001
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=one_row, catalogs=[GAIA, HIP])
    session.add(CatalogFetch(star_id=star.id, catalog="tycho2", status="error", error_message="down"))
    session.flush()
    age_fetches(session, star, {"gaia_dr3": 3.0, "hipparcos": 60.0})
    catalogs = [GAIA, HIP, make_catalog("tycho2")]
    assert fresh_catalog_keys(session, star, catalogs, max_age_days=30) == {
        "gaia_dr3"
    }  # old and failed: not fresh
    assert fresh_catalog_keys(session, star, catalogs, max_age_days=90) == {"gaia_dr3", "hipparcos"}


def test_a_cached_refresh_queries_only_what_is_stale_or_failed(session) -> None:  # noqa: ANN001
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=one_row, catalogs=[GAIA, HIP])
    age_fetches(session, star, {"gaia_dr3": 1.0, "hipparcos": 90.0})
    asked: list[str] = []

    def counting(catalog, ra, dec):  # noqa: ANN001, ANN202
        asked.append(catalog.key)
        return one_row()

    lines: list[str] = []
    refresh_star(
        session, "HD 1", query=counting, catalogs=[GAIA, HIP], max_age_days=30, progress=lines.append
    )
    assert asked == ["hipparcos"]  # Gaia was fetched yesterday and is kept
    assert lines[-1] == "2 of 2 catalogs (hipparcos), 1 from the cache"
    assert star.parallax_source == "gaia_dr3"  # the kept Gaia values still give the adopted astrometry


def test_a_refresh_without_a_cache_queries_everything(session) -> None:  # noqa: ANN001
    star = get_or_fetch_star(session, "HD 1", resolver=make_resolver([]), query=one_row, catalogs=[GAIA, HIP])
    assert star is not None
    asked: list[str] = []

    def counting(catalog, ra, dec):  # noqa: ANN001, ANN202
        asked.append(catalog.key)
        return one_row()

    refresh_star(session, "HD 1", query=counting, catalogs=[GAIA, HIP])
    assert sorted(asked) == ["gaia_dr3", "hipparcos"]


def test_the_cache_lifetime_and_worker_count_come_from_the_environment(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("AVALANCHEDB_CACHE_DAYS", raising=False)
    monkeypatch.delenv("AVALANCHEDB_FETCH_WORKERS", raising=False)
    assert cache_days() == 30.0 and vizier.fetch_workers() == 6
    monkeypatch.setenv("AVALANCHEDB_CACHE_DAYS", "7")
    monkeypatch.setenv("AVALANCHEDB_FETCH_WORKERS", "2")
    assert cache_days() == 7.0 and vizier.fetch_workers() == 2
    monkeypatch.setenv("AVALANCHEDB_CACHE_DAYS", "soon")
    monkeypatch.setenv("AVALANCHEDB_FETCH_WORKERS", "many")
    assert cache_days() == 30.0 and vizier.fetch_workers() == 6  # bad values fall back to the defaults


# --- a failing mirror gives a clear error ---


class FakeResponse:
    def __init__(self, status_code: int, text: str = "<VOTABLE></VOTABLE>") -> None:
        self.status_code, self.text = status_code, text


class FakeClient:
    def __init__(self, parsed: object) -> None:
        self.parsed = parsed

    def _parse_result(self, response: FakeResponse) -> object:
        return self.parsed


def test_a_mirror_that_answers_500_is_an_http_error_not_a_type_error() -> None:
    with pytest.raises(vizier.VizierError, match="HTTP 500"):
        vizier.read_response(FakeClient(None), FakeResponse(500, "<html>Internal Server Error</html>"))


def test_an_unreadable_page_is_reported_as_such() -> None:
    with pytest.raises(vizier.VizierError, match="unreadable response"):
        vizier.read_response(FakeClient(None), FakeResponse(200))


def test_a_good_response_gives_its_tables() -> None:
    assert vizier.read_response(FakeClient(["table"]), FakeResponse(200)) == ["table"]
    with pytest.raises(vizier.VizierError, match="database unavailable"):
        vizier.read_response(FakeClient([]), FakeResponse(200, "<INFO>STDB_ERR</INFO>"))
