"""Copy the built static site into the GitHub Pages repository, as its `avalanche/` folder.

    uv run python static/export.py     # first: rebuild the data
    uv run python static/publish.py    # then: copy it to ../jontymarshall.github.io/avalanche/

Nothing is committed or pushed: that is what publishes the site, so it stays a step of its own.
"""

import argparse
import shutil
import sys
from pathlib import Path

SITE = Path(__file__).parent / "site"
DEFAULT_PAGES_REPO = Path(__file__).parents[2] / "jontymarshall.github.io"
NEEDED = ["index.html", "app.js", "style.css", "data/index.json", "data/table.json", "vendor/plotly.min.js"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pages_repo", nargs="?", type=Path, default=DEFAULT_PAGES_REPO)
    repo = parser.parse_args().pages_repo

    missing = [name for name in NEEDED if not (SITE / name).is_file()]
    if missing:
        sys.exit(f"the site is not built ({', '.join(missing)} missing): run static/export.py first")
    if not (repo / ".git").is_dir():
        sys.exit(f"{repo} is not a git repository")

    target = repo / "avalanche"
    shutil.rmtree(target, ignore_errors=True)  # this folder holds only the copy of the site
    shutil.copytree(SITE, target)
    (repo / ".nojekyll").touch()  # serve the files as they are, without GitHub's site builder
    files = [f for f in target.rglob("*") if f.is_file()]
    print(f"copied {len(files)} files ({sum(f.stat().st_size for f in files) / 1e6:.0f} MB) to {target}")


if __name__ == "__main__":
    main()
