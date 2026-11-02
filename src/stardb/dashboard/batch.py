"""Batch jobs on the group page: queue a fetch, refresh or fit for many stars and watch them run.

Plain functions (no Dash), so tests need no browser; the layout and callbacks are in `group_page.py`.
"""

import re

from dash import html

from stardb.dashboard.client import ApiClient, ApiError
from stardb.models import normalize_name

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
            names.setdefault(normalize_name(name), name)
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


def names_from_filters(api: ApiClient, params: dict[str, str]) -> tuple[str, str]:
    """The names of the stars matching the group page's filters, one per line, with a message.

    Only the first MAX_NAMES go in, because a batch takes no more."""
    try:
        names = [n for n in api.points({**params, "columns": "main_id"})["main_id"] if n]
    except ApiError as error:
        return "", str(error)
    if not names:
        return "", "No stars match the filters."
    message = f"{len(names)} stars match the filters."
    if len(names) > MAX_NAMES:
        message += f" Only the first {MAX_NAMES} are used."
    return "\n".join(names[:MAX_NAMES]), message
