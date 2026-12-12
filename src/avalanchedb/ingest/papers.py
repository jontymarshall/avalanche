"""Ingest values published in one paper, for one or more targets.

`get_data_from_pdf(session, ["HD 10647", "HD 10700"], "2017MNRAS.470.3606H")`:

1. looks for the paper's reviewed CSV in `config/papers/`, then for one read earlier in `data/papers/`;
2. with neither, downloads the PDF from arXiv (found through ADS), has Claude Code read it
   (`avalanchedb.ingest.extract`) and writes the CSV to `data/papers/<bibcode>.csv`;
3. loads the rows of the requested objects into the database.

A machine-read CSV is not reviewed: correct it and ingest again, and move it to `config/papers/` (and commit
it) once checked. If the paper cannot be read automatically
(Claude Code is not installed or signed in, for instance), its text is saved and the pages mentioning each
object are reported (status "needs_extraction").

Only extracted numbers and citations are stored, never the paper's text.

Standard CSV, one row per value (blank cells allowed except where noted):

    object          the paper's label for the target (required)
    parameter       a name from `PARAMETERS`, `flux`, or `measurement:<name>` for anything else (required)
    value           number; for a limit, the limit itself (required)
    err_lo, err_hi  positive 1-sigma errors, blank for none and for limits
    is_upper_limit, is_lower_limit   1 / 0
    unit            must match the parameter's unit in `PARAMETERS`; any unit for `measurement:`;
                    Jy, mJy or uJy for `flux`. Blank means the standard unit.
    regime          scattered_light, thermal_ir, far_ir or mm (required for geometry parameters and `flux`)
    instrument      e.g. ALMA, SCUBA-2 (names the photometry band together with the wavelength)
    wavelength_um   observing wavelength (required for `flux`; stored with geometry)
    component       cold (default), warm, ...
    page, table, note   where in the paper the number is, for review
    limit_sigma     significance of an upper-limit flux, e.g. 3 (stored with the photometry point)
"""

import csv
import logging
import os
import re
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.catalogs import DEFAULT_CATALOGS_PATH, FLUX_UNIT_TO_JY
from avalanchedb.db import refresh_star_orientation
from avalanchedb.ingest.extract import ExtractionError, claude_rows, model_name, pdf_pages
from avalanchedb.ingest.pipeline import store_star
from avalanchedb.ingest.simbad import SimbadStar, StarNotFoundError, resolve_name
from avalanchedb.models import CatalogFetch, Disk, DiskObservation, Measurement, Photometry, Star
from avalanchedb.names import name_key

logger = logging.getLogger(__name__)

PROJECT_ROOT = DEFAULT_CATALOGS_PATH.parent.parent
CURATED_DIR = DEFAULT_CATALOGS_PATH.parent / "papers"  # reviewed CSVs, committed
CACHE_DIR = PROJECT_ROOT / "data" / "papers"  # PDFs, extracted text and machine-read CSVs, not committed
RETRY_AFTER_SECONDS = 600  # a paper that could not be read is not sent again for this long
_reading = threading.Lock()  # one reading at a time, so jobs for one paper read it once
_failures: dict[str, tuple[float, str]] = {}  # paper stem -> (when, why)

CSV_COLUMNS = [
    "object",
    "parameter",
    "value",
    "err_lo",
    "err_hi",
    "is_upper_limit",
    "is_lower_limit",
    "unit",
    "regime",
    "instrument",
    "wavelength_um",
    "component",
    "page",
    "table",
    "note",
    "limit_sigma",
]
REGIMES = {"scattered_light", "thermal_ir", "far_ir", "mm"}
FLUX_UNITS = ("Jy", "mJy", "uJy")


@dataclass(frozen=True)
class Parameter:
    """Where a standard parameter goes: a `Disk` or `DiskObservation` attribute, or a long-format measurement.

    The database column is `<base><suffix>`; errors are `<base>_err_lo<suffix>` and `<base>_err_hi<suffix>`.
    """

    target: str  # "disk", "observation" or "measurement"
    base: str
    suffix: str
    unit: str  # the standard unit; "" for dimensionless
    upper_limit_flag: str | None = None
    lower_limit_flag: str | None = None


def _disk(base: str, suffix: str, unit: str) -> Parameter:
    return Parameter("disk", base, suffix, unit)


def _obs(base: str, suffix: str, unit: str, upper: str | None = None, lower: str | None = None) -> Parameter:
    return Parameter("observation", base, suffix, unit, upper, lower)


PARAMETERS: dict[str, Parameter] = {
    # disk-wide values
    "fractional_luminosity": _disk("fractional_luminosity", "", ""),
    "dust_temperature_k": _disk("dust_temperature", "_k", "K"),
    "blackbody_radius_au": _disk("blackbody_radius", "_au", "au"),
    "dust_mass_mearth": _disk("dust_mass", "_mearth", "Mearth"),
    "eccentricity": _disk("eccentricity", "", ""),
    "orientation_angle_deg": _disk("orientation_angle", "_deg", "deg"),
    # resolved geometry (needs a regime)
    "radius_au": _obs("radius", "_au", "au", "radius_is_upper_limit"),
    "width_au": _obs("width", "_au", "au", "width_is_upper_limit"),
    "peak_radius_au": _obs("peak_radius", "_au", "au"),
    "inner_slope": _obs("inner_slope", "", ""),
    "outer_slope": _obs("outer_slope", "", ""),
    "aspect_ratio": _obs("aspect_ratio", "", "", "aspect_ratio_is_upper_limit"),
    "inclination_deg": _obs(
        "inclination", "_deg", "deg", "inclination_is_upper_limit", "inclination_is_lower_limit"
    ),
    "position_angle_deg": _obs("position_angle", "_deg", "deg"),
    # stellar values from the paper: kept as measurements, never overwriting the adopted star fields
    "lstar": Parameter("measurement", "lstar", "", "Lsun"),
    "rstar": Parameter("measurement", "rstar", "", "Rsun"),
    "tstar": Parameter("measurement", "tstar", "", "K"),
    "mstar": Parameter("measurement", "mstar", "", "Msun"),
    "age_myr": Parameter("measurement", "age_myr", "", "Myr"),
    "distance_pc": Parameter("measurement", "distance_pc", "", "pc"),
}
PARAMETER_NAMES = sorted([*PARAMETERS, "flux", "measurement:<name>"])

Resolver = Callable[[str], SimbadStar]
HttpGet = Callable[[str, dict[str, str]], bytes]


class PaperNotAvailableError(RuntimeError):
    """The paper's PDF could not be fetched; supply `pdf_path`."""


@dataclass
class PaperRow:
    """One validated CSV row."""

    number: int  # line in the CSV, for messages
    label: str
    parameter: str
    value: float
    err_lo: float | None
    err_hi: float | None
    upper: bool
    lower: bool
    unit: str
    regime: str
    instrument: str
    wavelength_um: float | None
    component: str
    limit_sigma: float | None


@dataclass
class PaperReport:
    status: str  # "loaded" or "needs_extraction"
    article: str
    stored: dict[str, int] = field(default_factory=dict)  # requested object -> number of values stored
    missing_objects: list[str] = field(default_factory=list)  # requested, but not in the CSV
    unresolved_objects: dict[str, str] = field(default_factory=dict)  # requested, but SIMBAD failed
    rejected: list[str] = field(default_factory=list)  # "line N: reason"
    ignored_labels: list[str] = field(default_factory=list)  # CSV targets nobody asked for
    csv_path: Path | None = None
    text_path: Path | None = None
    pages: dict[str, list[int]] = field(default_factory=dict)  # object -> pages that mention it
    machine_read: bool = False  # the values come from an unreviewed, machine-read CSV
    problem: str = ""  # why the paper could not be read automatically


# --- file names ---


def paper_stem(bibcode: str) -> str:
    """A bibcode as a safe file name: "2025A&A...693A.151M" -> "2025A_A...693A.151M"."""
    return re.sub(r"[^A-Za-z0-9.\-]", "_", bibcode)


def curated_csv_path(bibcode: str) -> Path:
    return CURATED_DIR / f"{paper_stem(bibcode)}.csv"


# --- reading and validating the CSV ---


def _number(text: str) -> float | None:
    text = text.strip()
    return float(text) if text else None


def _flag(text: str) -> bool:
    return text.strip().lower() in {"1", "true", "yes", "y"}


def parse_row(number: int, raw: dict[str, str]) -> PaperRow:
    """Validate one CSV row. Raises ValueError with a readable reason."""
    label = (raw.get("object") or "").strip()
    parameter = (raw.get("parameter") or "").strip()
    if not label or not parameter:
        raise ValueError("object and parameter are required")
    try:
        value = _number(raw.get("value") or "")
        err_lo, err_hi = _number(raw.get("err_lo") or ""), _number(raw.get("err_hi") or "")
        wavelength = _number(raw.get("wavelength_um") or "")
        sigma = _number(raw.get("limit_sigma") or "")
    except ValueError as error:
        raise ValueError(f"not a number: {error}") from error
    if value is None:
        raise ValueError("value is required")
    if any(e is not None and e < 0 for e in (err_lo, err_hi)):
        raise ValueError("errors must be positive numbers")

    unit = (raw.get("unit") or "").strip()
    regime = (raw.get("regime") or "").strip()
    upper, lower = _flag(raw.get("is_upper_limit") or ""), _flag(raw.get("is_lower_limit") or "")
    if upper and lower:
        raise ValueError("a value cannot be both an upper and a lower limit")
    if regime and regime not in REGIMES:
        raise ValueError(f"regime {regime!r} is not one of {sorted(REGIMES)}")

    if parameter == "flux":
        if unit not in FLUX_UNITS:
            raise ValueError(f"flux needs a unit of {FLUX_UNITS}")
        if wavelength is None or not regime:
            raise ValueError("flux needs wavelength_um and regime")
        if lower:
            raise ValueError("a flux can only be an upper limit")
    elif parameter.startswith("measurement:"):
        if not parameter.removeprefix("measurement:").strip():
            raise ValueError("measurement: needs a name")
    elif parameter in PARAMETERS:
        spec = PARAMETERS[parameter]
        if unit and unit != spec.unit:
            raise ValueError(f"{parameter} must be in {spec.unit or 'no unit'}, not {unit!r}")
        if spec.target == "observation" and not regime:
            raise ValueError(f"{parameter} needs a regime")
        if upper and not spec.upper_limit_flag or lower and not spec.lower_limit_flag:
            raise ValueError(f"{parameter} cannot be a {'upper' if upper else 'lower'} limit")
    else:
        raise ValueError(f"unknown parameter {parameter!r}; use one of {PARAMETER_NAMES}")

    if upper or lower:
        err_lo = err_hi = None  # a limit carries no errors
    instrument = (raw.get("instrument") or "").strip()
    component = (raw.get("component") or "").strip() or "cold"
    return PaperRow(
        number, label, parameter, value, err_lo, err_hi, upper, lower, unit, regime,
        instrument, wavelength, component, sigma if upper else None,
    )  # fmt: skip


def read_paper_csv(path: Path) -> tuple[list[PaperRow], list[str]]:
    """All valid rows of a standard CSV, and "line N: reason" for each invalid one."""
    rows: list[PaperRow] = []
    problems: list[str] = []
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in ("object", "parameter", "value") if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path.name} lacks required columns {missing}")
        for number, raw in enumerate(reader, start=2):  # line 1 is the header
            try:
                rows.append(parse_row(number, raw))
            except ValueError as error:
                problems.append(f"line {number}: {error}")
    return rows, problems


# --- storing ---


def _set_value(target: object, spec: Parameter, row: PaperRow) -> None:
    setattr(target, f"{spec.base}{spec.suffix}", row.value)
    setattr(target, f"{spec.base}_err_lo{spec.suffix}", row.err_lo)
    setattr(target, f"{spec.base}_err_hi{spec.suffix}", row.err_hi)
    if spec.upper_limit_flag:
        setattr(target, spec.upper_limit_flag, row.upper)
    if spec.lower_limit_flag:
        setattr(target, spec.lower_limit_flag, row.lower)


def _mean_error(row: PaperRow) -> float | None:
    errors = [e for e in (row.err_lo, row.err_hi) if e is not None]
    return sum(errors) / len(errors) if errors else None


def store_paper_rows(
    session: Session, star: Star, rows: list[PaperRow], bibcode: str, source_key: str
) -> None:
    """Replace everything this paper contributed for `star` with `rows`. Caller commits.

    Values go on a disk row of the paper's own (per component), measurements and photometry hang off a
    catalog_fetches row, so loading again replaces them cleanly. Other sources' rows are untouched.
    """
    catalog = source_key
    old = session.scalars(
        select(CatalogFetch).where(CatalogFetch.star_id == star.id, CatalogFetch.catalog == catalog)
    ).first()
    if old is not None:
        session.delete(old)
    for disk in [d for d in star.disks if d.bibcode == bibcode]:
        star.disks.remove(disk)
    session.flush()

    fetch = CatalogFetch(star=star, catalog=catalog, status="matched", source_id=rows[0].label)
    session.add(fetch)
    disks: dict[str, Disk] = {}
    observations: dict[tuple[str, str, str, float | None], DiskObservation] = {}

    def disk_for(component: str) -> Disk:
        if component not in disks:
            disk = Disk(component=component, method="literature", bibcode=bibcode)
            disk.is_primary = not any(d.is_primary for d in [*star.disks, *disks.values()])
            disks[component] = disk
        return disks[component]

    for row in rows:
        if row.parameter == "flux":
            point = f"{row.instrument or 'paper'}.{row.wavelength_um:g}um"
            scale = FLUX_UNIT_TO_JY[row.unit]  # type: ignore[index]
            star.photometry.append(
                Photometry(
                    fetch=fetch, band=point, wavelength_um=float(row.wavelength_um or 0.0),
                    flux_jy=row.value * scale,
                    flux_err_jy=None if _mean_error(row) is None else float(_mean_error(row) or 0) * scale,
                    is_upper_limit=row.upper, upper_limit_sigma=row.limit_sigma, catalog=catalog,
                    bibcode=bibcode,
                )
            )  # fmt: skip
        elif row.parameter.startswith("measurement:") or PARAMETERS[row.parameter].target == "measurement":
            spec = PARAMETERS.get(row.parameter)
            name = row.parameter.removeprefix("measurement:") if spec is None else spec.base
            star.measurements.append(
                Measurement(
                    fetch=fetch, parameter=name, value=row.value, error=_mean_error(row),
                    unit=row.unit or (spec.unit if spec else None), catalog=catalog, bibcode=bibcode,
                )
            )  # fmt: skip
        elif PARAMETERS[row.parameter].target == "disk":
            _set_value(disk_for(row.component), PARAMETERS[row.parameter], row)
        else:
            key = (row.component, row.regime, row.instrument, row.wavelength_um)
            disk = disk_for(row.component)
            if key not in observations:
                observations[key] = DiskObservation(
                    regime=row.regime, instrument=row.instrument or None, wavelength_um=row.wavelength_um,
                    source=source_key, bibcode=bibcode,
                )  # fmt: skip
                disk.observations.append(observations[key])
            _set_value(observations[key], PARAMETERS[row.parameter], row)

    for disk in disks.values():
        star.disks.append(disk)
    refresh_star_orientation(star)


def _matches(label: str, wanted: set[str]) -> bool:
    return name_key(label) in wanted


def load_paper_csv(
    session: Session,
    objects: list[str],
    article: str,
    path: Path,
    *,
    resolver: Resolver = resolve_name,
    source_key: str | None = None,
) -> PaperReport:
    """Load the rows of `objects` from a standard CSV into the database. Commits."""
    report = PaperReport(status="loaded", article=article, csv_path=path)
    rows, report.rejected = read_paper_csv(path)
    key = source_key or f"paper_{paper_stem(article)}"
    claimed: set[str] = set()
    for name in objects:
        try:
            simbad_star = resolver(name)
        except (StarNotFoundError, RuntimeError) as error:
            report.unresolved_objects[name] = str(error)
            continue
        # the paper may use any of the star's names, not the one the caller typed
        wanted = {name_key(n) for n in [name, *simbad_star.identifiers]}
        mine = [row for row in rows if _matches(row.label, wanted)]
        if not mine:
            report.missing_objects.append(name)
            continue
        claimed.update(name_key(row.label) for row in mine)
        star = store_star(session, simbad_star, queried_name=name)
        session.flush()
        store_paper_rows(session, star, mine, article, key)
        report.stored[name] = len(mine)
    report.ignored_labels = sorted({row.label for row in rows if name_key(row.label) not in claimed})
    session.commit()
    return report


# --- fetching and preparing the paper ---


def _default_http_get(url: str, headers: dict[str, str]) -> bytes:
    """GET `url`, checking certificates against the operating system's store.

    The ADS server does not send its intermediate certificate, so a check against a bundled list of root
    certificates (as `requests` does) fails; Windows can complete the chain. The Authorization header is not
    repeated to a redirect target.
    """
    request = urllib.request.Request(url, headers={"User-Agent": "avalanchedb"})
    for name, value in headers.items():
        request.add_unredirected_header(name, value)
    with urllib.request.urlopen(request, timeout=60, context=ssl.create_default_context()) as response:
        return response.read()


def find_pdf_url(bibcode: str, token: str, http_get: HttpGet = _default_http_get) -> str:
    """Ask ADS for the paper's arXiv identifier and return the arXiv PDF URL."""
    import json
    from urllib.parse import quote

    query = quote(f'bibcode:"{bibcode}"')
    body = http_get(
        f"https://api.adsabs.harvard.edu/v1/search/query?q={query}&fl=identifier",
        {"Authorization": f"Bearer {token}"},
    )
    docs = json.loads(body).get("response", {}).get("docs", [])
    identifiers = docs[0].get("identifier", []) if docs else []
    for identifier in identifiers:
        if identifier.lower().startswith("arxiv:"):
            return f"https://arxiv.org/pdf/{identifier.split(':', 1)[1]}"
    raise PaperNotAvailableError(
        f"{bibcode}: ADS lists no arXiv version; download the PDF yourself and pass pdf_path"
    )


def fetch_pdf(bibcode: str, *, token: str | None = None, http_get: HttpGet = _default_http_get) -> Path:
    """Download the paper's PDF into the cache (once). The ADS token comes from ADS_API_TOKEN."""
    target = CACHE_DIR / f"{paper_stem(bibcode)}.pdf"
    if target.exists():
        return target
    token = token or os.environ.get("ADS_API_TOKEN")
    if not token:
        raise PaperNotAvailableError("set the ADS_API_TOKEN environment variable, or pass pdf_path")
    url = find_pdf_url(bibcode, token, http_get)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target.write_bytes(http_get(url, {}))
    return target


def extract_text(pdf_path: Path, text_path: Path) -> list[str]:
    """Write the PDF's text to `text_path` with `=== PAGE n` markers; return the text of each page."""
    pages = pdf_pages(pdf_path)
    text_path.parent.mkdir(parents=True, exist_ok=True)
    text_path.write_text(
        "\n".join(f"=== PAGE {number}\n{text}" for number, text in enumerate(pages, start=1)),
        encoding="utf-8",
    )
    return pages


def _squash(text: str) -> str:
    """Upper-case with all whitespace removed: PDF text often loses or doubles spaces ("HDnumber")."""
    return re.sub(r"\s+", "", text).upper()


def _row_start_patterns(aliases: list[str]) -> list[re.Pattern[str]]:
    """Tables often list "HD 10647" as a bare "10647" at the start of a row: patterns for those."""
    numbers = {
        m.group(1) for alias in aliases if (m := re.fullmatch(r"(?:HD|HIP|HR)\s*(\d+)", alias.strip(), re.I))
    }
    return [re.compile(rf"(?m)^\s*{number}(?!\d)") for number in numbers]


def locate_objects(pages: list[str], names: dict[str, list[str]]) -> dict[str, list[int]]:
    """Pages (1-based) mentioning each object, ignoring spacing and case.

    Matches any of the object's names anywhere on the page, and a bare catalog number (HD/HIP/HR) at the start
    of a line, which is how tables list stars.
    """
    squashed = [_squash(page) for page in pages]
    found: dict[str, list[int]] = {}
    for label, aliases in names.items():
        row_starts = _row_start_patterns(aliases)
        found[label] = [
            number
            for number, (page, text) in enumerate(zip(squashed, pages, strict=True), start=1)
            if any(_squash(alias) in page for alias in aliases) or any(p.search(text) for p in row_starts)
        ]
    return found


def prepare_paper(
    objects: list[str],
    article: str,
    *,
    pdf_path: Path | None = None,
    resolver: Resolver = resolve_name,
    http_get: HttpGet = _default_http_get,
) -> PaperReport:
    """Fetch the paper, extract its text and report where each object is mentioned."""
    report = PaperReport(status="needs_extraction", article=article, csv_path=curated_csv_path(article))
    pdf = pdf_path or fetch_pdf(article, http_get=http_get)
    report.text_path = CACHE_DIR / f"{paper_stem(article)}.txt"
    pages = extract_text(pdf, report.text_path)
    names: dict[str, list[str]] = {}
    for name in objects:
        try:
            names[name] = [name, *resolver(name).identifiers]
        except (StarNotFoundError, RuntimeError) as error:
            report.unresolved_objects[name] = str(error)
            names[name] = [name]
    report.pages = locate_objects(pages, names)
    return report


# --- reading the paper automatically ---


def machine_csv_path(bibcode: str) -> Path:
    """Where the CSV that Claude read from a paper is kept."""
    return CACHE_DIR / f"{paper_stem(bibcode)}.csv"


def write_paper_csv(path: Path, rows: list[dict[str, object]]) -> None:
    """Write rows as a standard CSV, marked as machine-read in the note column; all or nothing."""

    def cell(value: object) -> object:
        if value is None or value is False:
            return ""
        return 1 if value is True else value

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    with partial.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            note = f"machine-read ({model_name()}); {row.get('note') or ''}".rstrip("; ")
            writer.writerow({key: cell(value) for key, value in {**row, "note": note}.items()})
    partial.replace(path)


def read_paper_automatically(
    article: str, *, pdf_path: Path | None = None, http_get: HttpGet = _default_http_get
) -> Path:
    """The machine-read CSV of a paper, made now if there is none: download the PDF and have Claude read it.

    Raises `ExtractionError` when it cannot be read and `PaperNotAvailableError` when there is no PDF.
    """
    path = machine_csv_path(article)
    with _reading:
        if path.exists():
            return path
        stem = paper_stem(article)
        if stem in _failures and time.monotonic() - _failures[stem][0] < RETRY_AFTER_SECONDS:
            raise ExtractionError(_failures[stem][1])
        pdf = pdf_path or fetch_pdf(article, http_get=http_get)
        try:
            write_paper_csv(path, claude_rows(pdf))
        except ExtractionError as error:
            _failures[stem] = (time.monotonic(), str(error))
            raise
    return path


# --- the entry point ---


def get_data_from_pdf(
    session: Session,
    objects: str | list[str],
    article: str,
    *,
    csv_path: Path | None = None,
    pdf_path: Path | None = None,
    source_key: str | None = None,
    resolver: Resolver = resolve_name,
    http_get: HttpGet = _default_http_get,
) -> PaperReport:
    """Load what one paper says about one or more objects.

        get_data_from_pdf(session, ["HD 10647", "HD 10700"], "2017MNRAS.470.3606H")

    `article` is the paper's bibcode and `objects` one name or a list (SIMBAD resolves each; the paper may use
    any of the star's names). The paper's reviewed CSV is used if there is one, else its machine-read CSV,
    which is made first by downloading the PDF and having Claude read it. The report says what was stored,
    missing or rejected. If the paper cannot be read automatically the status is "needs_extraction",
    `report.problem` says why and `report.pages` where each object is mentioned.
    `source_key` is the name the values are filed under for source priority (default `paper_<bibcode>`).
    """
    names = [objects] if isinstance(objects, str) else list(objects)
    path = csv_path or curated_csv_path(article)
    machine_read = False
    if not path.exists():
        try:
            path = read_paper_automatically(article, pdf_path=pdf_path, http_get=http_get)
            machine_read = True
        except ExtractionError as error:
            try:
                report = prepare_paper(
                    names, article, pdf_path=pdf_path, resolver=resolver, http_get=http_get
                )
            except Exception:  # a PDF whose text cannot be read still gets a report
                logger.warning("%s: no text could be saved", article, exc_info=True)
                report = PaperReport(status="needs_extraction", article=article)
            report.problem = str(error)
            return report
    report = load_paper_csv(session, names, article, path, resolver=resolver, source_key=source_key)
    report.machine_read = machine_read
    return report
