"""Put the stars of a table (a CSV file whose first column holds star names) into the database.

Names in published tables carry footnote marks. In the Cao et al. (2023) table the marks are LaTeX
superscripts between dollar signs ("HD166$^{r}$"); `clean_star_name` removes them before anything is sent to
SIMBAD. Each distinct star is then fetched exactly as a request for it on the dashboard would be
(`get_or_fetch_star`: SIMBAD, every catalog, the curated paper values). A star already stored under any of its
names is skipped, so an interrupted import is finished by running it again.

    uv run python scripts/import_star_list.py E:/mydata/cao2023/Table1.csv
"""

import csv
import logging
import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from avalanchedb.db import find_star_by_name
from avalanchedb.ingest.simbad import SimbadError, StarNotFoundError
from avalanchedb.names import name_key

logger = logging.getLogger(__name__)

_MARKS = re.compile(r"\$[^$]*\$")  # "$^{r}$": a footnote mark in LaTeX


def clean_star_name(raw: str) -> str:
    """A star name without the text between dollar signs and without surrounding or repeated white space.

    "HD166$^{r}$" -> "HD166"; "HD1237A$^{p}$" -> "HD1237A"; "  V* AI  Lep " -> "V* AI Lep".
    """
    return " ".join(_MARKS.sub("", raw).split())


def read_star_names(path: Path, column: str | int = 0) -> list[str]:
    """The cleaned star names of a CSV file's `column` (the first by default), header skipped, blanks and
    repeats left out (two spellings of one name count as a repeat), in file order."""
    names: dict[str, str] = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        index = header.index(column) if isinstance(column, str) else column
        for row in reader:
            name = clean_star_name(row[index]) if index < len(row) else ""
            if name:
                names.setdefault(name_key(name), name)
    return list(names.values())


@dataclass
class ImportResult:
    """What happened to one name: `status` is "added", "already_stored", "not_found" or "failed"."""

    name: str
    status: str
    main_id: str = ""
    message: str = ""


def import_one(
    factory: sessionmaker[Session], name: str, fetch: Callable[[Session, str], object]
) -> ImportResult:
    """Fetch one star in its own session. `fetch(session, name)` is `get_or_fetch_star` (or a stand-in)."""
    try:
        with factory() as session:
            if (star := find_star_by_name(session, name)) is not None:
                return ImportResult(name, "already_stored", star.main_id)
            star = fetch(session, name)
            return ImportResult(name, "added", star.main_id)  # type: ignore[attr-defined]
    except StarNotFoundError:
        return ImportResult(name, "not_found", message="SIMBAD does not know this name")
    except SimbadError as error:
        return ImportResult(name, "failed", message=f"SIMBAD: {error}"[:300])
    except Exception as error:  # noqa: BLE001 - one bad star must not stop the rest of the list
        logger.exception("importing %s failed", name)
        return ImportResult(name, "failed", message=f"{type(error).__name__}: {error}"[:300])


def import_star_names(
    factory: sessionmaker[Session],
    names: list[str],
    fetch: Callable[[Session, str], object],
    *,
    workers: int = 2,
) -> Iterator[ImportResult]:
    """Import `names`, `workers` stars at a time, yielding each result as soon as it is known (a caller can
    write a report and print progress while the long fetches run). One star's catalogs are already queried
    concurrently and every service has a rate limit (`ingest/limits.py`), so a few workers are enough."""
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(import_one, factory, name, fetch) for name in names]
        for future in as_completed(futures):
            yield future.result()
