import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from avalanchedb.ingest import extract, papers
from avalanchedb.ingest.papers import (
    PaperNotAvailableError,
    get_data_from_pdf,
    locate_objects,
    paper_stem,
    parse_row,
    read_paper_csv,
)
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError
from avalanchedb.models import Disk, DiskObservation, Measurement, Photometry, Star

HEADER = ",".join(papers.CSV_COLUMNS) + "\n"
ROWS = """HD 10647,radius_au,151,8,8,,,au,mm,SCUBA-2,850,,12,4,
HD 10647,inclination_deg,68,5,5,,,deg,mm,SCUBA-2,850,,12,4,
HD 10647,position_angle_deg,156,3,3,,,deg,mm,SCUBA-2,850,,12,4,
HD 10647,eccentricity,0.12,0.03,0.05,,,,,,,,13,5,
HD 10647,flux,20.1,2.7,2.7,,,mJy,mm,SCUBA-2,850,,9,2,
HD 10647,flux,2800,,,1,,mJy,mm,SCUBA-2,450,,9,2,5 sigma,5
HD 10647,lstar,1.6,0.04,0.04,,,Lsun,,,,,12,3,
HD 10647,measurement:beta,0.7,0.1,0.1,,,,,,,,12,3,
q1 Eri b,radius_au,10,1,1,,,au,mm,ALMA,1300,,3,1,
HD 10700,radius_au,380,,,1,,au,mm,SCUBA-2,850,,12,3,
HD 99999,radius_au,50,5,5,,,au,mm,SCUBA-2,850,,1,1,
"""


def write_csv(tmp_path, body: str = ROWS):
    path = tmp_path / "paper.csv"
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def resolver(name: str) -> SimbadStar:
    stars = {
        "hd 10647": SimbadStar(1, "* q01 Eri", 1.0, 1.0, None, None, ("* q01 Eri", "HD 10647", "q1 Eri")),
        "q1 eri": SimbadStar(1, "* q01 Eri", 1.0, 1.0, None, None, ("* q01 Eri", "HD 10647", "q1 Eri")),
        "hd 10700": SimbadStar(2, "* tau Cet", 2.0, 2.0, None, None, ("* tau Cet", "HD 10700")),
    }
    if name.lower() not in stars:
        raise StarNotFoundError(name)
    return stars[name.lower()]


def test_paper_stem() -> None:
    assert paper_stem("2025A&A...693A.151M") == "2025A_A...693A.151M"


def test_parse_row_rules() -> None:
    good = {"object": "X", "parameter": "radius_au", "value": "5", "regime": "mm", "unit": "au"}
    assert parse_row(2, good).value == 5.0
    bad = [
        ({**good, "unit": "pc"}, "must be in au"),
        ({**good, "regime": ""}, "needs a regime"),
        ({**good, "regime": "radio"}, "regime"),
        ({**good, "parameter": "bogus"}, "unknown parameter"),
        ({**good, "value": ""}, "value is required"),
        ({**good, "value": "abc"}, "not a number"),
        ({**good, "err_lo": "-1"}, "positive"),
        ({**good, "is_lower_limit": "1"}, "cannot be a lower limit"),
        ({**good, "is_upper_limit": "1", "is_lower_limit": "1"}, "both"),
        ({"object": "X", "parameter": "flux", "value": "1", "unit": "mJy"}, "wavelength_um and regime"),
        ({"object": "X", "parameter": "flux", "value": "1", "regime": "mm", "wavelength_um": "850"}, "unit"),
        ({**good, "parameter": "eccentricity", "is_upper_limit": "1", "unit": ""}, "cannot be a upper limit"),
        ({"object": "", "parameter": "radius_au", "value": "1"}, "required"),
    ]
    for raw, message in bad:
        with pytest.raises(ValueError, match=message):
            parse_row(2, raw)


def test_limits_drop_errors() -> None:
    row = parse_row(2, {"object": "X", "parameter": "radius_au", "value": "5", "regime": "mm", "err_lo": "1",
                        "err_hi": "1", "is_upper_limit": "1"})  # fmt: skip
    assert row.upper and row.err_lo is None and row.err_hi is None


def test_read_reports_bad_rows_with_line_numbers(tmp_path) -> None:
    path = write_csv(tmp_path, "HD 1,bogus,1,,,,,,,,,,,,\nHD 1,radius_au,5,,,,,au,mm,,,,,,\n")
    rows, problems = read_paper_csv(path)
    assert len(rows) == 1 and problems == [
        "line 2: unknown parameter 'bogus'; use one of " + str(papers.PARAMETER_NAMES)
    ]


def test_missing_required_columns(tmp_path) -> None:
    path = tmp_path / "bad.csv"
    path.write_text("object,value\nX,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="lacks required columns"):
        read_paper_csv(path)


def test_loads_several_objects_from_one_paper(session, tmp_path) -> None:
    path = write_csv(tmp_path)
    report = get_data_from_pdf(
        session, ["HD 10647", "HD 10700", "HD 77777"], "2017MNRAS.470.3606H", csv_path=path, resolver=resolver
    )
    assert report.status == "loaded"
    assert report.stored == {"HD 10647": 8, "HD 10700": 1}  # the "q1 Eri b" row is a different label
    assert list(report.unresolved_objects) == ["HD 77777"] and report.missing_objects == []
    assert report.ignored_labels == ["HD 99999", "q1 Eri b"]

    star = session.scalars(select(Star).where(Star.simbad_oid == 1)).one()
    disk = star.disks[0]
    assert disk.is_primary and disk.component == "cold" and disk.bibcode == "2017MNRAS.470.3606H"
    assert (disk.eccentricity, disk.eccentricity_err_lo, disk.eccentricity_err_hi) == (0.12, 0.03, 0.05)
    obs = disk.observations[0]
    assert (obs.regime, obs.instrument, obs.wavelength_um) == ("mm", "SCUBA-2", 850.0)
    assert (obs.radius_au, obs.radius_err_hi_au, obs.inclination_deg) == (151.0, 8.0, 68.0)
    assert (
        disk.inclination_deg == 68.0 and disk.position_angle_deg == 156.0
    )  # adopted from the mm observation
    assert obs.source == "paper_2017MNRAS.470.3606H"

    flux, limit = sorted(star.photometry, key=lambda p: p.wavelength_um, reverse=True)
    assert flux.band == "SCUBA-2.850um" and flux.flux_jy == pytest.approx(20.1e-3)
    assert limit.is_upper_limit and limit.flux_jy == pytest.approx(2.8) and limit.flux_err_jy is None
    assert limit.upper_limit_sigma == 5.0 and flux.upper_limit_sigma is None
    named = {m.parameter: (m.value, m.unit) for m in star.measurements}
    assert named == {"lstar": (1.6, "Lsun"), "beta": (0.7, None)}

    other = session.scalars(select(Star).where(Star.simbad_oid == 2)).one().disks[0]
    assert other.observations[0].radius_is_upper_limit and other.observations[0].radius_err_lo_au is None


def test_paper_may_use_another_name_for_the_object(session, tmp_path) -> None:
    path = write_csv(tmp_path, "q1 Eri,radius_au,5,,,,,au,mm,,,,,,\n")
    report = get_data_from_pdf(session, "HD 10647", "X", csv_path=path, resolver=resolver)
    assert report.stored == {"HD 10647": 1}


def test_loading_again_replaces_and_does_not_duplicate(session, tmp_path) -> None:
    path = write_csv(tmp_path)
    for _ in range(2):
        get_data_from_pdf(session, ["HD 10647"], "2017MNRAS.470.3606H", csv_path=path, resolver=resolver)
    assert len(session.scalars(select(Disk)).all()) == 1
    assert len(session.scalars(select(DiskObservation)).all()) == 1
    assert len(session.scalars(select(Photometry)).all()) == 2
    assert len(session.scalars(select(Measurement)).all()) == 2


def test_two_papers_do_not_disturb_each_other(session, tmp_path) -> None:
    first = write_csv(tmp_path, "HD 10647,radius_au,151,8,8,,,au,mm,SCUBA-2,850,,,,\n")
    second = tmp_path / "second.csv"
    second.write_text(HEADER + "HD 10647,radius_au,140,5,5,,,au,mm,ALMA,1300,,,,\n", encoding="utf-8")
    get_data_from_pdf(session, "HD 10647", "PAPER1", csv_path=first, resolver=resolver)
    get_data_from_pdf(
        session, "HD 10647", "PAPER2", csv_path=second, resolver=resolver, source_key="alma_paper"
    )
    star = session.scalars(select(Star)).one()
    assert sorted(d.bibcode for d in star.disks) == ["PAPER1", "PAPER2"]
    assert sum(d.is_primary for d in star.disks) == 1
    get_data_from_pdf(session, "HD 10647", "PAPER1", csv_path=first, resolver=resolver)
    assert sorted(d.bibcode for d in session.scalars(select(Disk))) == ["PAPER1", "PAPER2"]


def test_unresolvable_object_is_reported(session, tmp_path) -> None:
    report = get_data_from_pdf(session, ["Nonsense 1"], "X", csv_path=write_csv(tmp_path), resolver=resolver)
    assert list(report.unresolved_objects) == ["Nonsense 1"] and report.stored == {}


def test_locate_objects_ignores_spacing_and_case() -> None:
    pages = ["intro text", "Table 2: hd10647 (q1 Eri) 5.1", "nothing", "HD  10700 is described"]
    found = locate_objects(
        pages, {"HD 10647": ["HD 10647", "q1 Eri"], "HD 10700": ["HD 10700"], "none": ["Z 1"]}
    )
    assert found == {"HD 10647": [2], "HD 10700": [4], "none": []}


def test_find_pdf_url_uses_the_arxiv_identifier() -> None:
    seen = {}

    def http_get(url: str, headers: dict[str, str]) -> bytes:
        seen["url"], seen["headers"] = url, headers
        body = {
            "response": {"docs": [{"identifier": ["2017MNRAS.470.3606H", "arXiv:1706.01218", "10.1093/x"]}]}
        }
        return json.dumps(body).encode()

    assert papers.find_pdf_url("2017MNRAS.470.3606H", "TOKEN", http_get) == "https://arxiv.org/pdf/1706.01218"
    assert seen["headers"] == {"Authorization": "Bearer TOKEN"} and "bibcode" in seen["url"]

    def no_arxiv(url: str, headers: dict[str, str]) -> bytes:
        return json.dumps({"response": {"docs": [{"identifier": ["10.1093/x"]}]}}).encode()

    with pytest.raises(PaperNotAvailableError, match="pdf_path"):
        papers.find_pdf_url("X", "TOKEN", no_arxiv)


def test_fetch_needs_a_token_and_caches_the_pdf(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(papers, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    with pytest.raises(PaperNotAvailableError, match="ADS_API_TOKEN"):
        papers.fetch_pdf("2017MNRAS.470.3606H")

    calls = []

    def http_get(url: str, headers: dict[str, str]) -> bytes:
        calls.append(url)
        if "adsabs" in url:
            return json.dumps({"response": {"docs": [{"identifier": ["arXiv:1706.01218"]}]}}).encode()
        return b"%PDF-fake"

    path = papers.fetch_pdf("2017MNRAS.470.3606H", token="T", http_get=http_get)
    assert path.read_bytes() == b"%PDF-fake" and len(calls) == 2
    assert papers.fetch_pdf("2017MNRAS.470.3606H", token="T", http_get=http_get) == path and len(calls) == 2


def test_without_a_csv_the_paper_is_prepared_for_extraction(session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(papers, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(papers, "CURATED_DIR", tmp_path / "curated")
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    monkeypatch.setattr(
        papers, "extract_text", lambda _pdf, text_path: ["no mention", "HD 10647 in Table 3", "q1 Eri again"]
    )
    report = get_data_from_pdf(session, ["HD 10647", "Nonsense 1"], "2017X", pdf_path=pdf, resolver=resolver)
    assert report.status == "needs_extraction"
    assert report.pages == {"HD 10647": [2, 3], "Nonsense 1": []}
    assert list(report.unresolved_objects) == ["Nonsense 1"]
    assert report.csv_path == tmp_path / "curated" / "2017X.csv"
    assert session.scalars(select(Star)).all() == []  # nothing is stored until a CSV exists


def test_locate_finds_bare_catalog_numbers_at_the_start_of_table_rows() -> None:
    table = "Table 2\n10647 q1 Eri 2.0 P 20.1\n10700 4.0 P"
    pages = ["see HD 99 elsewhere", table, "values 110647 and x10647"]
    found = locate_objects(pages, {"HD 10647": ["HD 10647"], "HD 10700": ["HD 10700"]})
    assert found == {"HD 10647": [2], "HD 10700": [2]}  # 110647 and x10647 are other numbers


def test_lawler_2014_gives_tau_ceti_a_resolved_herschel_belt(session) -> None:  # noqa: ANN001
    """The committed CSV for Lawler et al. (2014) gives a resolved far-infrared belt."""
    from avalanchedb.ingest.stored_sources import apply_paper_csvs
    from avalanchedb.models import Alias
    from avalanchedb.sed.fit import resolved_radius, resolved_width

    star = Star(simbad_oid=10700, main_id="* tau Cet", ra_deg=26.0, dec_deg=-15.9)
    star.aliases.extend([Alias("* tau Cet"), Alias("HD 10700"), Alias("tau Cet")])
    session.add(star)
    session.commit()
    assert "2014MNRAS.444.2665L" in apply_paper_csvs(session, star)
    session.commit()
    radius = resolved_radius(star)
    assert radius is not None and radius.value == 29.0 and resolved_width(star) == 52.0
    observation = star.disks[0].observations[0]
    assert (observation.regime, observation.inclination_deg, observation.position_angle_deg) == (
        "far_ir",
        35.0,
        105.0,
    )


def test_a_paper_without_a_csv_is_read_once_and_loaded(session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(papers, "CURATED_DIR", tmp_path / "curated")
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    calls = []

    def read(path):
        calls.append(path)
        row = {"object": "HD 10647", "parameter": "radius_au", "value": 100.0, "err_lo": 2.0, "err_hi": 2.0}
        return [row | {"unit": "au", "regime": "far_ir", "is_upper_limit": False, "note": "Table A1"}]

    monkeypatch.setattr(papers, "claude_rows", read)
    for _ in range(2):
        report = papers.get_data_from_pdf(session, ["HD 10647"], "2099TEST", pdf_path=pdf, resolver=resolver)
        assert report.status == "loaded" and report.machine_read and report.stored == {"HD 10647": 1}
    assert len(calls) == 1  # the second time the stored CSV is used
    written = papers.machine_csv_path("2099TEST").read_text(encoding="utf-8")
    assert "machine-read (claude-sonnet-5-5); Table A1" in written


def test_claude_rows_runs_claude_code_without_tools_or_api_key(tmp_path, monkeypatch) -> None:
    pdf = tmp_path / "paper.pdf"
    monkeypatch.setattr(extract, "pdf_pages", lambda path: ["Table 1", "HD 10647 100"])
    monkeypatch.setenv("AVALANCHEDB_CLAUDE_BIN", "claude-for-tests")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.delenv("AVALANCHEDB_CLAUDE_USE_API_KEY", raising=False)
    monkeypatch.delenv("AVALANCHEDB_CLAUDE_MODEL", raising=False)
    rows = [{"parameter": "radius_au", "value": 1}, {"parameter": "dust_mass_mearth", "value": 2}]
    seen = {}

    def runner_giving(stdout: str, returncode: int = 0):
        def run(command: list[str], **options: object) -> SimpleNamespace:
            seen.update(options, command=command)
            return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)

        return run

    good = json.dumps({"is_error": False, "structured_output": {"rows": rows}})
    assert extract.claude_rows(pdf, runner_giving(good)) == [{"parameter": "radius_au", "value": 1}]
    command = seen["command"]
    assert command[:2] == ["claude-for-tests", "-p"]
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--model") + 1] == "claude-sonnet-5-5"
    assert seen["input"] == "=== PAGE 1\nTable 1\n=== PAGE 2\nHD 10647 100"
    assert "ANTHROPIC_API_KEY" not in seen["env"]

    monkeypatch.setenv("AVALANCHEDB_CLAUDE_USE_API_KEY", "1")
    extract.claude_rows(pdf, runner_giving(good))
    assert seen["env"]["ANTHROPIC_API_KEY"] == "not-a-real-key"

    signed_out = json.dumps({"is_error": True, "result": "Please run /login"})
    with pytest.raises(extract.ExtractionError, match="/login"):
        extract.claude_rows(pdf, runner_giving(signed_out, returncode=1))
    with pytest.raises(extract.ExtractionError, match="expected table"):
        extract.claude_rows(pdf, runner_giving(json.dumps({"is_error": False, "result": "done"})))


def test_claude_rows_says_when_claude_code_is_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(extract, "pdf_pages", lambda path: ["text"])
    monkeypatch.delenv("AVALANCHEDB_CLAUDE_BIN", raising=False)
    monkeypatch.setattr(extract.shutil, "which", lambda name: None)
    with pytest.raises(extract.ExtractionError, match="not installed"):
        extract.claude_rows(tmp_path / "paper.pdf")
