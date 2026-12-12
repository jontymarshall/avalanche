import pytest
from test_services import GAIA, gaia_query

from avalanchedb.db import init_db, make_engine, make_session_factory
from avalanchedb.ingest.simbad import SimbadError, SimbadStar, StarNotFoundError
from avalanchedb.ingest.starlist import clean_star_name, import_star_names, read_star_names
from avalanchedb.models import Star
from avalanchedb.services import get_or_fetch_star

CSV = """Names,Fe/H,distance
HD105,-0.45,38.83
HD166$^{r}$,0.08,13.77
HD1237A$^{p}$,-0.47,17.55
HD 105,0,1
,0,2
"V* AI Lep",0,3
Nosuch 1,0,4
HD999$^{gr}$ ,0,5
"""


def test_footnote_marks_between_dollar_signs_are_removed() -> None:
    assert clean_star_name("HD166$^{r}$") == "HD166"
    assert clean_star_name("HD9672$^{gr}$") == "HD9672"
    assert clean_star_name("  V*  AI Lep ") == "V* AI Lep"
    assert clean_star_name("HD1$^{a}$B$^{b}$") == "HD1B"  # every mark goes
    assert clean_star_name("HD 10647") == "HD 10647"


def test_names_are_read_from_the_first_column_without_blanks_or_repeats(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "table.csv"
    path.write_text(CSV, encoding="utf-8-sig")
    assert read_star_names(path) == ["HD105", "HD166", "HD1237A", "V* AI Lep", "Nosuch 1", "HD999"]
    assert read_star_names(path, "Names")[0] == "HD105"
    assert read_star_names(path, 2)[:2] == ["38.83", "13.77"]  # any column can be named by position


def resolver(sent: list[str]):
    def resolve(name: str) -> SimbadStar:
        sent.append(name)
        if name.lower().startswith("nosuch"):
            raise StarNotFoundError(name)
        if name.lower().startswith("down"):
            raise SimbadError("server unreachable")
        number = int("".join(c for c in name if c.isdigit()) or 0)
        return SimbadStar(number, f"HD {number}", 10.0 + number, -20.0, "Star", "G0", (f"HD {number}",))

    return resolve


@pytest.fixture
def factory(tmp_path):  # noqa: ANN001, ANN201
    engine = make_engine(f"sqlite:///{tmp_path / 'list.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


def test_the_list_is_imported_with_clean_names_and_a_second_run_adds_nothing(factory) -> None:  # noqa: ANN001
    sent: list[str] = []

    def fetch(session, name):  # noqa: ANN001, ANN202
        return get_or_fetch_star(session, name, resolver=resolver(sent), query=gaia_query(), catalogs=[GAIA])

    names = ["HD105", "HD166", "HD1237A", "Nosuch 1", "Down 2"]
    first = {r.name: r for r in import_star_names(factory, names, fetch, workers=2)}
    assert [first[n].status for n in names] == ["added", "added", "added", "not_found", "failed"]
    assert first["HD105"].main_id == "HD 105" and "unreachable" in first["Down 2"].message
    assert not any("$" in name for name in sent)  # SIMBAD never sees a mark
    with factory() as session:
        assert session.query(Star).count() == 3

    sent.clear()
    again = {r.name: r.status for r in import_star_names(factory, ["HD105", "hd 166", "HD1237A"], fetch)}
    assert again == {"HD105": "already_stored", "hd 166": "already_stored", "HD1237A": "already_stored"}
    assert sent == []  # known stars are answered from the database, spelling aside
