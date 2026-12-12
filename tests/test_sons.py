import pytest
from sqlalchemy import select

from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError
from avalanchedb.ingest.sons import (
    SonsRow,
    ingest_sons,
    parse_table2_text,
    parse_table3_text,
    parse_table4_text,
    read_csv,
    read_geometry_csv,
)
from avalanchedb.models import Disk, DiskObservation, Photometry, Star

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


TABLE3 = """HD Other L(1) header
377 1.2\u00b10.03 3.8\u00b11.4 \u2013 0.0\u20131.4 56\u00b16 27\u00b14 <290 3.6\u00b10.8
9672 49Cet 17\u00b10.3 9\u00b10.6 79\u2013129 0.9\u20131.1 59\u00b12 92\u00b15 421\u00b116(2) 20.0\u00b12.2
CEAnt 0.05\u00b10.01 16.9\u00b11.7 \u2013 0.0\u20132.5 19\u00b18 49\u00b130 <380 24.1\u00b111.8
"""
TABLE4 = """9672 49Cet 450 17.5\u00b10.5 11.0\u00b10.7 7.1\u00b10.5 420\u00b116 74\u00b113 130\u00b110
15745 850 21.9\u00b13.5 <15 8.1\u00b13.5 514\u00b1111 (cid:62)22 164\u00b121
172167 \u03b1Lyr;Vega 450 21.6\u00b10.7 18.1\u00b10.8 9.5\u00b10.7 73\u00b13 34\u00b12 40\u00b117
850 38.1\u00b10.8 32.3\u00b10.9 17.5\u00b10.8 135\u00b13 35 45\u00b119
"""


def test_parse_table4_text() -> None:
    rows = parse_table4_text(TABLE4)
    assert [(r.name, r.wavelength_um) for r in rows] == [
        ("HD 9672", 450.0),
        ("HD 15745", 850.0),
        ("HD 172167", 450.0),
        ("HD 172167", 850.0),  # continuation line takes the previous target
    ]
    assert (rows[0].radius_au, rows[0].radius_err_au, rows[0].inclination_err_deg) == (420.0, 16.0, 13.0)
    assert rows[1].inclination_deg == 22.0 and rows[1].inclination_is_lower_limit
    assert rows[3].inclination_deg == 35.0 and rows[3].inclination_err_deg is None
    assert not rows[3].inclination_is_lower_limit


def test_parse_table3_text() -> None:
    rows = parse_table3_text(TABLE3, skip={"HD 9672"})
    assert [r.name for r in rows] == ["HD 377", "TWA 7"]
    assert rows[0].radius_au == 290.0 and rows[0].radius_is_upper_limit and rows[0].radius_err_au is None


def test_shipped_geometry_csv() -> None:
    rows = read_geometry_csv()
    assert len(rows) == 51  # 17 resolved rows (16 discs, Vega twice) + 34 upper limits
    assert sum(r.inclination_deg is not None for r in rows) == 17
    assert sum(r.radius_is_upper_limit for r in rows) == 34


def test_ingest_geometry_sets_observations_and_orientation(session) -> None:
    geometry = parse_table4_text(TABLE4)[:2]
    ingest_sons(session, [], geometry, resolver=lambda name: resolver_for(name))
    obs = session.scalars(select(DiskObservation).order_by(DiskObservation.wavelength_um)).all()
    assert [(o.regime, o.instrument, o.source) for o in obs] == [("mm", "SCUBA-2", "sons")] * 2
    limit = next(o for o in obs if o.inclination_is_lower_limit)
    assert limit.inclination_deg == 22.0 and limit.inclination_err_lo_deg is None
    disk = session.scalars(select(Disk).join(DiskObservation).where(DiskObservation.id == limit.id)).one()
    assert disk.is_primary and disk.inclination_deg == 22.0 and disk.inclination_is_lower_limit


def test_upper_limit_radius_has_no_errors(session) -> None:
    ingest_sons(session, [], parse_table3_text(TABLE3), resolver=lambda name: resolver_for(name))
    obs = session.scalars(select(DiskObservation).where(DiskObservation.radius_au == 290.0)).one()
    assert obs.radius_is_upper_limit and obs.radius_err_lo_au is None and obs.inclination_deg is None


def test_sons_and_reasons_disks_coexist(session) -> None:
    from avalanchedb.db import wide_table

    ingest_sons(session, [], parse_table4_text(TABLE4)[1:2], resolver=lambda name: resolver_for(name))
    star = session.scalars(select(Star)).one()
    star.disks.append(Disk(method="literature", component="cold", bibcode="other"))
    session.add(
        DiskObservation(disk=star.disks[1], regime="mm", source="other", radius_au=99.0, wavelength_um=1300.0)
    )
    session.commit()
    wide = wide_table(session, catalog_priority=["other", "sons"]).loc[star.id]
    assert wide["disk_mm_radius_au"] == 99.0  # best by priority, found on a non-primary disk row


def test_reingest_geometry_does_not_duplicate(session) -> None:
    for _ in range(2):
        ingest_sons(session, [], parse_table4_text(TABLE4)[:2], resolver=lambda name: resolver_for(name))
    assert len(session.scalars(select(Disk)).all()) == 2
    assert len(session.scalars(select(DiskObservation)).all()) == 2


def resolver_for(name: str) -> SimbadStar:
    """A fake SIMBAD that knows every name, giving each its own oid."""
    oid = abs(hash(name)) % 1_000_000
    return SimbadStar(oid, name, 1.0, 1.0, None, None, (name,))
