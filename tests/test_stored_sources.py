from sqlalchemy import select

from avalanchedb.ingest import sons
from avalanchedb.ingest.stored_sources import (
    apply_paper_csvs,
    apply_sons_tables,
    apply_stored_sources,
    bibcode_from_stem,
)
from avalanchedb.models import Alias, Photometry, Star

HEADER = (
    "object,parameter,value,err_lo,err_hi,is_upper_limit,is_lower_limit,unit,regime,instrument,wavelength_um"
)
PAPER = f"""{HEADER}
HD 7,flux,12.5,1.5,1.5,,,mJy,far_ir,SPIRE,250
HD 99,flux,3,0.5,0.5,,,mJy,far_ir,SPIRE,250
"""
SONS_TABLE = """name,disc,flux850_mjy,err850_mjy,limit850,flux450_mjy,err450_mjy,limit450
HD 7,P,5.3,1.0,0,90.0,,1
"""
GEOMETRY = (
    "name,wavelength_um,radius_au,radius_err_au,radius_is_upper_limit,inclination_deg,inclination_err_deg,"
    "inclination_is_lower_limit,position_angle_deg,position_angle_err_deg\n"
)


def make_star(session, names=("HD 7", "HIP 7")) -> Star:
    star = Star(simbad_oid=7, main_id="HD 7", ra_deg=1.0, dec_deg=2.0)
    star.aliases = [Alias(name) for name in names]
    session.add(star)
    session.flush()
    return star


def test_bibcode_is_recovered_from_the_file_name() -> None:
    assert bibcode_from_stem("2025A_A...693A.151M") == "2025A&A...693A.151M"
    assert bibcode_from_stem("2017MNRAS.470.3606H") == "2017MNRAS.470.3606H"


def test_paper_csv_rows_for_the_star_are_stored(session, tmp_path) -> None:
    (tmp_path / "2018MNRAS.475.3046S.csv").write_text(PAPER, encoding="utf-8")
    star = make_star(session)
    assert apply_paper_csvs(session, star, tmp_path) == ["2018MNRAS.475.3046S"]
    points = session.scalars(select(Photometry).where(Photometry.star_id == star.id)).all()
    assert [round(p.flux_jy, 4) for p in points] == [0.0125]
    assert points[0].bibcode == "2018MNRAS.475.3046S"


def test_applying_twice_does_not_duplicate(session, tmp_path) -> None:
    (tmp_path / "2018MNRAS.475.3046S.csv").write_text(PAPER, encoding="utf-8")
    star = make_star(session)
    apply_paper_csvs(session, star, tmp_path)
    apply_paper_csvs(session, star, tmp_path)
    assert len(session.scalars(select(Photometry)).all()) == 1


def test_star_not_in_any_paper_is_left_alone(session, tmp_path) -> None:
    (tmp_path / "2018MNRAS.475.3046S.csv").write_text(PAPER, encoding="utf-8")
    star = make_star(session, names=("HD 8",))
    star.main_id = "HD 8"
    assert apply_paper_csvs(session, star, tmp_path) == []


def test_sons_tables_apply_by_any_stored_name(session, tmp_path) -> None:
    (tmp_path / "t2.csv").write_text(SONS_TABLE, encoding="utf-8")
    (tmp_path / "geo.csv").write_text(GEOMETRY, encoding="utf-8")
    star = make_star(session)
    assert apply_sons_tables(session, star, tmp_path / "t2.csv", tmp_path / "geo.csv")
    bands = {p.band for p in session.scalars(select(Photometry).where(Photometry.star_id == star.id))}
    assert bands == {"SCUBA2.850", "SCUBA2.450"}


def test_repository_files_give_hd_10647_its_850_micron_point_once(session) -> None:
    star = make_star(session, names=("HD 10647", "q01 Eri"))
    star.main_id = "* q01 Eri"
    assert sons.SONS_BIBCODE in apply_stored_sources(session, star)
    points = session.scalars(select(Photometry).where(Photometry.star_id == star.id)).all()
    assert [p for p in points if round(p.wavelength_um) == 850 and not p.is_upper_limit].__len__() == 1


def test_every_curated_paper_csv_is_valid() -> None:
    from avalanchedb.ingest.papers import CURATED_DIR, read_paper_csv

    for path in CURATED_DIR.glob("*.csv"):
        rows, problems = read_paper_csv(path)
        assert rows and not problems, (path.name, problems)


def test_reasons_table_gives_q1_eri_its_resolved_belt(session) -> None:
    from avalanchedb.models import DiskObservation

    star = make_star(session, names=("HD 10647", "q01 Eri"))
    star.main_id = "* q01 Eri"
    applied = apply_stored_sources(session, star)
    assert "2025A&A...693A.151M" in applied
    belt = session.scalars(select(DiskObservation).where(DiskObservation.source == "reasons")).one()
    assert (belt.regime, belt.radius_au, belt.width_au) == ("mm", 100.0, 70.0)
    assert not belt.radius_is_upper_limit
