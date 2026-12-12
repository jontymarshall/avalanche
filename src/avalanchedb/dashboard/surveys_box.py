"""The surveys menu of the sample page: plain functions, so tests need no browser."""

PREFERRED_DEFAULT = "REASONS"  # the survey a guest sees first, when it has stars


def label(survey: dict) -> str:
    """ "REASONS (Matra+2025), 87 stars": the alias when there is one, the key, and the number of stars."""
    first = survey.get("alias") or survey["key"]
    key = f" ({survey['key']})" if survey.get("alias") else ""
    return f"{first}{key} - {survey['stars']} stars"


def options(surveys: list[dict]) -> list[dict[str, str]]:
    """Menu entries for every defined survey, with or without stars. Each subset follows its parent survey,
    indented."""
    keys = {s["key"] for s in surveys}
    subsets: dict[str | None, list[dict]] = {}
    for survey in surveys:
        parent = survey.get("parent")
        subsets.setdefault(parent if parent in keys else None, []).append(survey)

    def entries(parent: str | None, depth: int) -> list[dict[str, str]]:
        found = []
        for survey in subsets.get(parent, []):
            found.append({"label": "- " * depth + label(survey), "value": survey["key"]})
            found += entries(survey["key"], depth + 1)
        return found

    return entries(None, 0)


def default_key(surveys: list[dict]) -> str | None:
    """The survey a guest starts on: REASONS if it has stars, else the first that does."""
    filled = [s for s in surveys if s["stars"]]
    for survey in filled:
        if PREFERRED_DEFAULT in (survey.get("alias"), survey["key"]):
            return survey["key"]
    return filled[0]["key"] if filled else None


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
