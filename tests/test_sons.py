import pytest
from sqlalchemy import select

from stardb.ingest.simbad import SimbadStar, StarNotFoundError
from stardb.ingest.sons import SonsRow, ingest_sons, parse_table2_text, read_csv
from stardb.models import Photometry

SAMPLE = """Table 2 header text that is not a row
377 4.0 P 5.3\u00b11.0 <90
HIP1368 1.0 \u2013 <4.2 <105
10647 q1 Eri 2.0 P 20.1\u00b12.7 <2800 Background galaxy contamination
17093 38Ari 5.0 \u2013 (8.8\u00b10.9) <110 Peak is 10'' offset; likely a background object
GJ322 2.0 P 7.3\u00b11.4 57\u00b111
"""


def test_parse_table2_text() -> None:
    rows = parse_table2_text(SAMPLE)
    assert [r.name for r in rows] == ["HD 377", "HIP 1368", "HD 10647", "GJ 322"]  # bracketed row skipped
    assert rows[0] == SonsRow("HD 377", "P", 5.3, 1.0, False, 90.0, None, True)
    assert rows[1].limit850 and rows[1].flux850_mjy == 4.2 and rows[1].disc == ""
    assert rows[3].flux450_mjy == 57.0 and not rows[3].limit450


def test_shipped_csv_matches_paper() -> None:
    rows = read_csv()
    assert len(rows) == 95  # 100 targets minus 5 background-offset peaks
    assert sum(not r.limit450 for r in rows) == 14  # "14 targets reached the 450 um threshold"


def resolver(name: str) -> SimbadStar:
    if name != "HD 377":
        raise StarNotFoundError(name)
    return SimbadStar(1, "HD 377", 1.0, 1.0, None, None, ("HD 377",))


def test_ingest_stores_jy_and_limits(session) -> None:
    report = ingest_sons(session, parse_table2_text(SAMPLE), resolver=resolver)
    assert report.stored == ["HD 377"] and len(report.failed) == 3
    flux850, flux450 = sorted(
        session.scalars(select(Photometry)).all(), key=lambda p: p.wavelength_um, reverse=True
    )
    assert flux850.band == "SCUBA2.850" and flux850.flux_jy == pytest.approx(5.3e-3)
    assert flux850.flux_err_jy == pytest.approx(1.0e-3) and not flux850.is_upper_limit
    assert (
        flux450.is_upper_limit and flux450.flux_jy == pytest.approx(0.09) and flux450.upper_limit_sigma == 5.0
    )
    assert flux450.flux_err_jy is None


def test_reingest_does_not_duplicate(session) -> None:
    for _ in range(2):
        ingest_sons(session, parse_table2_text(SAMPLE), resolver=resolver)
    assert len(session.scalars(select(Photometry)).all()) == 2
