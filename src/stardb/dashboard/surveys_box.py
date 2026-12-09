"""The surveys menu of the sample page: plain functions, so tests need no browser."""

PREFERRED_DEFAULT = "REASONS"  # the survey a guest sees first, when it has stars


def label(survey: dict) -> str:
    """ "REASONS (Matra+2025), 87 stars": the alias when there is one, the key, and the number of stars."""
    first = survey.get("alias") or survey["key"]
    key = f" ({survey['key']})" if survey.get("alias") else ""
    return f"{first}{key} - {survey['stars']} stars"


def options(surveys: list[dict]) -> list[dict[str, str]]:
    """Menu entries for the surveys that have stars. A subset is indented under its survey's name."""
    by_key = {s["key"]: s for s in surveys}

    def depth(survey: dict) -> int:
        count, parent = 0, survey.get("parent")
        while parent in by_key and count < 10:
            count, parent = count + 1, by_key[parent].get("parent")
        return count

    return [{"label": "- " * depth(s) + label(s), "value": s["key"]} for s in surveys]


def default_key(surveys: list[dict]) -> str | None:
    """The survey a guest starts on: REASONS if it is there, else the first."""
    for survey in surveys:
        if PREFERRED_DEFAULT in (survey.get("alias"), survey["key"]):
            return survey["key"]
    return surveys[0]["key"] if surveys else None


def description(surveys: list[dict], key: str | None) -> str:
    """A line about the chosen survey: its name, papers and parent survey."""
    survey = next((s for s in surveys if s["key"] == key), None)
    if survey is None:
        return ""
    parts = [survey.get("name"), f"papers: {survey['bibcodes']}" if survey.get("bibcodes") else None]
    if survey.get("parent"):
        parts.append(f"part of {survey['parent']}")
    if survey.get("unresolved"):
        count = survey["unresolved"]
        parts.append(f"{count} listed name{'s' if count != 1 else ''} with no star yet (to cross-match)")
    return " | ".join(p for p in parts if p)
