import pytest
from sqlalchemy import text

from avalanchedb.db import backfill_name_keys, find_star_by_name, init_db, make_engine, make_session_factory
from avalanchedb.models import Alias, Star
from avalanchedb.names import name_key


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("HD10647", "HD 10647"),
        ("hd  10647", "HD 10647"),
        ("HD 010647", "HD 10647"),
        ("* HD 10647", "HD 10647"),
        ("q1 Eri", "* q01 Eri"),
        ("alpha Lyrae", "* alf Lyr"),
        ("α Lyr", "* alf Lyr"),
        ("tau Ceti", "* tau Cet"),
        ("alpha Canis Majoris", "* alf CMa"),
        ("NAME Vega", "Vega"),
        ("V* AU Mic", "AU Mic"),
        ("HIP8102", "HIP 8102"),
        ("Gaia DR3 012345", "Gaia DR3 12345"),
        ("2MASS J01440408-1556149", "2mass  j01440408-1556149"),
    ],
)
def test_spelling_variants_share_a_key(typed: str, stored: str) -> None:
    assert name_key(typed) == name_key(stored)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("HD 10647", "HD 10647 B"),
        ("HD 10647", "HD 10674"),
        ("TYC 1-234-1", "TYC 12-34-1"),
        ("HIP 1", "HIP 10"),
    ],
)
def test_different_stars_keep_different_keys(one: str, other: str) -> None:
    assert name_key(one) != name_key(other)


def test_an_empty_name_has_an_empty_key() -> None:
    assert name_key("") == name_key("   ") == ""


@pytest.fixture
def session(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'names.sqlite'}")
    init_db(engine)
    with make_session_factory(engine)() as session:
        yield session


def add_star(session, oid: int, main_id: str, *aliases: str) -> Star:  # noqa: ANN001
    star = Star(simbad_oid=oid, main_id=main_id, ra_deg=1.0, dec_deg=1.0)
    star.aliases.extend(Alias(name) for name in (main_id, *aliases))
    session.add(star)
    session.commit()
    return star


def test_lookup_ignores_syntax_quirks(session) -> None:  # noqa: ANN001
    star = add_star(session, 1, "* q01 Eri", "HD 10647", "HIP 7978")
    for typed in ("HD10647", "hd 10647", "HD 010647", "* HD 10647", "q1 Eri", "HIP7978", "  hd10647  "):
        assert find_star_by_name(session, typed) is star, typed
    assert find_star_by_name(session, "HD 10648") is None
    assert find_star_by_name(session, "") is None and find_star_by_name(session, "  ") is None


def test_an_exact_alias_beats_a_key_match(session) -> None:  # noqa: ANN001
    exact = add_star(session, 1, "HD 1", "X 5")
    other = add_star(session, 2, "HD 2", "X5")  # same key as "X 5", a different star
    assert find_star_by_name(session, "X5") is other and find_star_by_name(session, "x  5") is exact


def test_an_older_database_gets_its_name_keys(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "old.sqlite"
    engine = make_engine(f"sqlite:///{path}")
    init_db(engine)
    with make_session_factory(engine)() as session:
        add_star(session, 1, "HD 10647")
    with engine.begin() as connection:  # what a file from before the column holds
        connection.execute(text("UPDATE aliases SET name_key = NULL"))
    assert backfill_name_keys(engine) == 1
    init_db(engine)  # idempotent: the second start finds nothing to fill
    with make_session_factory(engine)() as session:
        assert find_star_by_name(session, "HD10647") is not None
    assert backfill_name_keys(engine) == 0
