"""Batch jobs, ingests and surveys on the administration page: queue work for many stars and watch it run.

Plain functions (no Dash), so tests need no browser; the layout and callbacks are in `admin_page.py`.
"""

import re

from dash import html

from avalanchedb.dashboard.client import ApiClient, ApiError
from avalanchedb.names import name_key

MAX_NAMES = 500  # the API's limit for one batch
ACTIONS = [
    {"label": "Fetch new stars", "value": "fetch"},
    {"label": "Refresh catalogs", "value": "refresh"},
    {"label": "Re-fit SEDs", "value": "fit"},
]
SHOWN_JOBS = 200  # the most recent jobs the table reads from the API
TABLE_ROWS = 50  # rows shown at once; the counts above the table cover them all


def parse_names(text: str | None) -> list[str]:
    """Star names typed or pasted into the box: one per line, or separated by commas or semicolons.

    Blank entries go, and so do repeats (the same name in other letters or spacing counts as a repeat)."""
    names: dict[str, str] = {}
    for part in re.split(r"[\n;,]+", text or ""):
        name = " ".join(part.split())
        if name:
            names.setdefault(name_key(name), name)
    return list(names.values())


def age_from(text: object) -> float | None:
    """The cache age in days typed into the box (None, the server's default, when blank or not a number)."""
    try:
        value = float(str(text).strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def start_batch(
    api: ApiClient, action: str | None, text: str | None, max_age: object
) -> tuple[str, str, list[str]]:
    """Queue the batch typed in the box. Returns (message class, message, ids of the queued jobs)."""
    names = parse_names(text)
    if not action:
        return "error", "Choose what to do with the stars.", []
    if not names:
        return "error", "Enter at least one star name.", []
    if len(names) > MAX_NAMES:
        return "error", f"{len(names)} names is too many; a batch takes at most {MAX_NAMES}.", []
    try:
        answer = api.start_batch(action, names, age_from(max_age) if action == "refresh" else None)
    except ApiError as error:
        return "error", str(error), []
    ids = [job["id"] for job in answer["jobs"]]
    skipped = answer["skipped"]
    text = f"Queued {len(ids)} job{'s' if len(ids) != 1 else ''}."
    if skipped:
        shown = ", ".join(skipped[:5]) + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "")
        text += f" Skipped {len(skipped)} not in the database yet: {shown}. Fetch them first."
    return ("ok" if ids else "error"), text, ids


def batch_jobs(api: ApiClient, ids: list[str] | None) -> list[dict]:
    """The current state of the jobs with these ids, in the order they were queued.

    Jobs the server no longer remembers (it restarted, or newer jobs pushed them out) are left out."""
    if not ids:
        return []
    by_id = {job["id"]: job for job in api.jobs(SHOWN_JOBS)}
    return [by_id[i] for i in ids if i in by_id]


def is_finished(job: dict) -> bool:
    return job["status"] in ("done", "failed")


def summary_text(jobs: list[dict]) -> str:
    """ "12 jobs: 7 done, 1 failed, 2 running, 2 waiting"."""
    if not jobs:
        return ""
    counts = {
        "done": sum(j["status"] == "done" for j in jobs),
        "failed": sum(j["status"] == "failed" for j in jobs),
        "running": sum(j["status"] == "running" for j in jobs),
        "waiting": sum(j["status"] == "queued" for j in jobs),
    }
    parts = [f"{n} {word}" for word, n in counts.items() if n]
    return f"{len(jobs)} job{'s' if len(jobs) != 1 else ''}: {', '.join(parts)}"


def job_rows(jobs: list[dict]) -> list[dict[str, str]]:
    """Table rows for the jobs still running or waiting first, then failures, then the finished ones."""
    order = {"running": 0, "queued": 1, "failed": 2, "done": 3}
    rows = []
    for job in sorted(jobs, key=lambda j: order.get(j["status"], 4)):
        word = "waiting" if job["status"] == "queued" else job["status"]
        rows.append(
            {
                "Star": job["star"] or job["name"],
                "Action": job["action"],
                "Status": word,
                "Details": job["progress"] or job["message"],
            }
        )
    return rows


def row_class(row: dict[str, str]) -> str | None:
    """Failed jobs in red, finished ones in a fainter colour."""
    return {"failed": "bad", "done": "dim"}.get(row["Status"])


def job_table(jobs: list[dict]) -> html.Div:
    """The jobs as a table (the first TABLE_ROWS); a short message for none."""
    rows = job_rows(jobs)
    if not rows:
        return html.P("No batch started yet.", className="muted")
    head = html.Thead(html.Tr([html.Th(name) for name in rows[0]]))
    body = html.Tbody(
        [html.Tr([html.Td(v) for v in row.values()], className=row_class(row)) for row in rows[:TABLE_ROWS]]
    )
    more = len(rows) - TABLE_ROWS
    note = html.P(f"…and {more} more.", className="muted") if more > 0 else None
    return html.Div([html.Div(html.Table([head, body]), className="scroll"), note])


def names_from_survey(api: ApiClient, survey: str | None) -> tuple[str, str]:
    """The names of the stars of a survey (subsets included), one per line, with a message.

    Only the first MAX_NAMES go in, because a batch takes no more."""
    if not survey:
        return "", "Choose a survey."
    try:
        names = [n for n in api.points({"survey": survey, "columns": "main_id"})["main_id"] if n]
    except ApiError as error:
        return "", str(error)
    if not names:
        return "", f"{survey} has no stars in the database."
    message = f"{len(names)} stars in {survey}."
    if len(names) > MAX_NAMES:
        message += f" Only the first {MAX_NAMES} are used."
    return "\n".join(names[:MAX_NAMES]), message


def start_ingest(
    api: ApiClient,
    kind: str | None,
    source: str | None,
    bibcode: str | None,
    text: str | None,
    survey: str | None,
) -> tuple[str, str, list[str]]:
    """Queue an ingest of a catalog or paper for the names in the box. A paper may be typed as a bibcode
    instead of chosen. Returns (message class, message, ids of the queued jobs)."""
    names = parse_names(text)
    chosen = (bibcode or "").strip() if kind == "paper" and (bibcode or "").strip() else source
    if kind not in ("paper", "catalog"):
        return "error", "Choose paper or catalogue.", []
    if not chosen:
        return "error", "Choose a source" + (" or type a bibcode." if kind == "paper" else "."), []
    if not names:
        return "error", "Enter at least one star name.", []
    if len(names) > MAX_NAMES:
        return "error", f"{len(names)} names is too many; an ingest takes at most {MAX_NAMES}.", []
    try:
        answer = api.start_ingest(kind, chosen, names, survey)
    except ApiError as error:
        return "error", str(error), []
    ids = [job["id"] for job in answer["jobs"]]
    return "ok", f"Queued {len(ids)} ingest job{'s' if len(ids) != 1 else ''} for {chosen}.", ids


def save_survey(
    api: ApiClient,
    key: str | None,
    alias: str | None,
    name: str | None,
    bibcodes: str | None,
    parent: str | None,
    star_names: str | None = None,
    star_bibcode: str | None = None,
) -> tuple[str, str]:
    """Make or change a survey from the form: (message class, message).

    A new survey (no survey has its key or alias yet) also gets the stored stars named in `star_names`, the
    box under "Add stored stars to a survey". An existing survey is only changed: its stars are added with
    that box's own button."""
    if not (key or "").strip():
        return "error", "A survey needs a key, such as Marshall+2026."
    codes = [c.strip() for c in re.split(r"[,;]+", bibcodes or "") if c.strip()]
    body = {
        "key": key.strip(), "alias": (alias or "").strip() or None, "name": (name or "").strip() or None,
        "bibcodes": codes or None, "parent": parent or None,
    }  # fmt: skip
    try:
        wanted = {name_key(text) for text in (body["key"], body["alias"]) if text}
        existed = any(wanted & {name_key(s["key"]), name_key(s.get("alias") or "")} for s in api.surveys())
        saved = api.save_survey(body)
    except ApiError as error:
        return "error", str(error)
    message = f"Saved the survey {saved['key']}."
    if not parse_names(star_names):
        return "ok", message
    if existed:
        return "ok", f"{message} It already existed, so press Add stars to add the stars in the box."
    kind, added = add_survey_stars(api, saved["key"], star_names, star_bibcode)
    return kind, f"{message} {added}"


def add_survey_stars(
    api: ApiClient, survey: str | None, text: str | None, bibcode: str | None
) -> tuple[str, str]:
    """Put the stored stars named in the box into a survey: (message class, message)."""
    names = parse_names(text)
    if not survey:
        return "error", "Choose a survey."
    if not names:
        return "error", "Enter at least one star name."
    try:
        answer = api.add_survey_members(survey, names, (bibcode or "").strip() or None)
    except ApiError as error:
        return "error", str(error)
    text = f"Added {answer['added']} star{'s' if answer['added'] != 1 else ''} to {survey}."
    missing = answer["missing"]
    if missing:
        shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
        text += f" Not in the database yet: {shown}. Ingest them first."
    return "ok", text
