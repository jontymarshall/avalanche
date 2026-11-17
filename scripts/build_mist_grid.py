"""Build the compact MIST isochrone grid (config/mist_grid.npz) from the full MIST v1.2 download.

    1. Download MIST_v1.2_vvcrit0.4_basic_isos.txz (221 MB) from
       https://waps.cfa.harvard.edu/MIST/model_grids.html and extract it to data/mist/.
    2. uv run python scripts/build_mist_grid.py [folder with the .iso files]

Keeps, for every [Fe/H] file, the isochrones every 0.1 dex in log age from 6.5 to 10.1 and the phases from
pre-main sequence to early AGB (-1 to 4), with the columns the fit needs. Writes config/mist_grid.npz and
its SHA-256.
"""

import hashlib
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FOLDER = ROOT / "data" / "mist" / "MIST_v1.2_vvcrit0.4_basic_isos"
LOG_AGES = np.round(np.arange(6.5, 10.11, 0.1), 2)
COLUMNS = ["log_age", "initial_mass", "star_mass", "log_L", "log_Teff", "log_g"]
LAST_PHASE = 4  # -1 pre-main sequence, 0 main sequence, 2 RGB, 3 core He burning, 4 early AGB


def read_isochrones(path: Path) -> np.ndarray:
    """The kept rows of one .iso file as an array with the columns of `COLUMNS` plus the phase."""
    header: list[str] = []
    rows: list[list[float]] = []
    wanted = {f"{age:.2f}" for age in LOG_AGES}
    with path.open() as handle:
        for line in handle:
            if line.startswith("#"):
                if "EEP" in line and "log10_isochrone_age_yr" in line:
                    header = line.lstrip("# ").split()
                continue
            fields = line.split()
            if not fields:
                continue
            if f"{float(fields[1]):.2f}" not in wanted:
                continue
            rows.append(
                [
                    float(fields[header.index(name)])
                    for name in (
                        "log10_isochrone_age_yr",
                        "initial_mass",
                        "star_mass",
                        "log_L",
                        "log_Teff",
                        "log_g",
                        "phase",
                    )
                ]
            )
    data = np.array(rows)
    return data[(data[:, 6] >= -1) & (data[:, 6] <= LAST_PHASE)]


def main() -> None:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FOLDER
    tables, fehs = [], []
    for path in sorted(folder.glob("*.iso")):
        feh = float(re.search(r"feh_([mp])(\d\.\d\d)", path.name).group(2)) * (
            -1 if "feh_m" in path.name else 1
        )
        data = read_isochrones(path)
        print(path.name, feh, len(data))
        tables.append(data[:, :6].astype(np.float32))
        fehs.append(feh)
    order = np.argsort(fehs)
    lengths = np.array([len(tables[i]) for i in order])
    out = ROOT / "config" / "mist_grid.npz"
    np.savez_compressed(
        out,
        feh=np.array(fehs)[order],
        lengths=lengths,
        rows=np.concatenate([tables[i] for i in order]),
        columns=np.array(COLUMNS),
    )
    out.with_suffix(".sha256").write_text(hashlib.sha256(out.read_bytes()).hexdigest() + "\n")
    print(out, out.stat().st_size / 1e6, "MB")


if __name__ == "__main__":
    main()
