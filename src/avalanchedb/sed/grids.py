"""Which stellar model grid the SED fits use: BT-NextGen (the default since 2026-12-10) or PHOENIX-ACES.

`load_grid()` gives the grid named by `AVALANCHEDB_MODEL_GRID` ("phoenix" or "btnextgen"; default
"btnextgen"), and `load_grid("btnextgen")` a named one. Both have the layout of `phoenix.PhoenixGrid`, so the
fit code does not care which it gets; `grid.name` says which, and the fit records it in
`stellar_fits.model_grid`.
"""

import os

from avalanchedb.sed import btnextgen, phoenix

MODEL_GRID_VARIABLE = "AVALANCHEDB_MODEL_GRID"
GRID_NAMES = ("phoenix", "btnextgen")
DEFAULT_GRID = "btnextgen"


def grid_name(name: str | None = None) -> str:
    """The grid to use: `name`, else AVALANCHEDB_MODEL_GRID, else "btnextgen". ValueError for any other
    name."""
    chosen = (name or os.environ.get(MODEL_GRID_VARIABLE) or DEFAULT_GRID).strip().lower().replace("-", "")
    if chosen not in GRID_NAMES:
        raise ValueError(f"unknown stellar model grid {chosen!r}; choose one of {', '.join(GRID_NAMES)}")
    return chosen


def load_grid(name: str | None = None) -> phoenix.PhoenixGrid:
    """The binned model grid called `name` (see `grid_name`)."""
    return btnextgen.load_grid() if grid_name(name) == "btnextgen" else phoenix.load_grid()
