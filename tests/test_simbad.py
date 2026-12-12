import numpy as np
import pytest
from astropy.table import Table
from sqlalchemy import func, select

from avalanchedb.db import find_star_by_name
from avalanchedb.ingest import simbad
from avalanchedb.ingest.pipeline import store_star
from avalanchedb.ingest.simbad import SimbadError, SimbadStar, StarNotFoundError, resolve_name
from avalanchedb.models import Alias, Star


def simbad_table(**overrides: object) -> Table:
    """A one-row table shaped like SIMBAD's TAP answer for HD 10647."""
    row = {
        "oid": 3339561,
        "main_id": "HD  10647",
        "ra": 25.6226,
        "dec": -53.7417,
        "otype": "PM*",
        "sp_type": "F9V",
        "ids": "HD  10647|q1 Eri|HIP 7978|* q01 Eri|Gaia DR3 4952555269282592640",
    }
    row.update(overrides)
    return Table(rows=[row], masked=True)


def hd_10647() -> SimbadStar:
    return resolve_name("hd 10647", query=lambda _adql: simbad_table())


def test_resolve_parses_row() -> None:
    star = hd_10647()

    assert star.oid == 3339561
    assert star.main_id == "HD 10647"  # whitespace collapsed
    assert (star.ra_deg, star.dec_deg) == (25.6226, -53.7417)
    assert star.object_type == "PM*"
    assert star.spectral_type == "F9V"
    assert star.identifiers[0] == "HD 10647"  # main_id first, not repeated from `ids`
    assert "q1 Eri" in star.identifiers
    assert len(star.identifiers) == len(set(star.identifiers))


def test_masked_optional_fields_become_none() -> None:
    table = simbad_table()
    table["sp_type"].mask = True
    table["otype"].mask = True

    star = resolve_name("HD 10647", query=lambda _adql: table)

    assert star.spectral_type is None
    assert star.object_type is None


def test_unknown_name_raises_not_found() -> None:
    empty = simbad_table()[:0]
    with pytest.raises(StarNotFoundError):
        resolve_name("not a star", query=lambda _adql: empty)


def test_missing_coordinates_raise() -> None:
    table = simbad_table()
    table["ra"].mask = True
    with pytest.raises(SimbadError, match="coordinates"):
        resolve_name("HD 10647", query=lambda _adql: table)


def test_empty_name_rejected() -> None:
    with pytest.raises(ValueError):
        resolve_name("   ", query=lambda _adql: simbad_table())


def test_query_is_escaped_and_whitespace_normalised() -> None:
    seen: list[str] = []

    def spy(adql: str) -> Table:
        seen.append(adql)
        return simbad_table()

    resolve_name("  hd   10647' OR 1=1 --", query=spy)

    assert "query_ident.id = 'hd 10647'' OR 1=1 --'" in seen[0]


def test_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def flaky(_adql: str) -> Table:
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("slow")
        return simbad_table()

    monkeypatch.setattr(simbad, "_run_tap_query", flaky)
    monkeypatch.setattr(simbad.time, "sleep", lambda _seconds: None)

    assert resolve_name("HD 10647").oid == 3339561
    assert len(calls) == 3


def test_gives_up_after_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    def always_fails(_adql: str) -> Table:
        raise ConnectionError("down")

    monkeypatch.setattr(simbad, "_run_tap_query", always_fails)
    monkeypatch.setattr(simbad.time, "sleep", lambda _seconds: None)

    with pytest.raises(SimbadError, match="3 attempts"):
        resolve_name("HD 10647")


def test_store_star_creates_star_with_all_aliases(session) -> None:
    star = store_star(session, hd_10647(), queried_name="hd10647")
    session.commit()

    assert star.main_id == "HD 10647"
    assert find_star_by_name(session, "q1 eri") == star
    assert find_star_by_name(session, "HIP 7978") == star
    assert find_star_by_name(session, "hd10647") == star  # the typed spelling is remembered


def test_store_star_twice_does_not_duplicate(session) -> None:
    first = store_star(session, hd_10647(), queried_name="HD 10647")
    session.commit()
    second = store_star(session, hd_10647(), queried_name="q1 Eri")
    session.commit()

    assert first.id == second.id
    assert session.scalar(select(func.count()).select_from(Star)) == 1
    alias_names = session.scalars(select(Alias.name_normalized)).all()
    assert len(alias_names) == len(set(alias_names))


def test_store_star_updates_changed_fields_and_adds_new_aliases(session) -> None:
    store_star(session, hd_10647())
    session.commit()

    updated = SimbadStar(
        oid=3339561,
        main_id="HD 10647",
        ra_deg=25.6226,
        dec_deg=-53.7417,
        object_type="Star",
        spectral_type="F9V",
        identifiers=("HD 10647", "GJ 66.1"),
    )
    star = store_star(session, updated)
    session.commit()

    assert star.object_type == "Star"
    assert find_star_by_name(session, "GJ 66.1") == star


def test_store_star_skips_alias_owned_by_another_star(session) -> None:
    other = SimbadStar(1, "OTHER", 1.0, 1.0, None, None, ("OTHER", "SHARED NAME"))
    store_star(session, other)
    session.commit()

    star = store_star(session, SimbadStar(2, "MINE", 2.0, 2.0, None, None, ("MINE", "shared  name")))
    session.commit()

    assert [alias.name for alias in star.aliases] == ["MINE"]
    assert find_star_by_name(session, "shared name").main_id == "OTHER"


def test_masked_array_helper_handles_plain_values() -> None:
    assert simbad._text_or_none(np.str_(" F9V ")) == "F9V"
    assert simbad._text_or_none("") is None


def test_simbad_proper_motion_is_read_and_stored_for_searches_only(session) -> None:
    star = resolve_name("hd 10647", query=lambda _adql: simbad_table(pmra=-1000.0, pmdec=500.0))
    assert (star.pm_ra_masyr, star.pm_dec_masyr) == (-1000.0, 500.0)
    stored = store_star(session, star)
    assert (stored.simbad_pm_ra_masyr, stored.simbad_pm_dec_masyr) == (-1000.0, 500.0)
    assert stored.pm_ra_masyr is None  # the adopted proper motion stays Gaia's


def test_a_missing_or_masked_proper_motion_is_none() -> None:
    assert hd_10647().pm_ra_masyr is None  # the column is absent
    table = simbad_table(pmra=1.0, pmdec=2.0)
    table["pmra"].mask = True
    star = simbad.parse_simbad_row(table)
    assert star.pm_ra_masyr is None and star.pm_dec_masyr == 2.0
