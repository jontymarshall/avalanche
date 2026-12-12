"""Build the binned BT-NextGen grid from the model files and write `config/btnextgen_grid.npz` and its
checksum.

    uv run python scripts/build_btnextgen_grid.py [data/bt-nextgen/models_<n>.tgz | folder] [--cache-only]

The source is the .tgz of models from the SVO theoretical spectra server (about 5 GB), or a folder of
extracted `*.BT-NextGen.7.dat.txt` files; the default is the first .tgz in `data/bt-nextgen/`. It reads
1,272 of the 2,075 models and takes about 15 minutes. The result is a few MB, committed in `config/` with
its SHA-256, so nothing else needs the model files. `--cache-only` writes `data/btnextgen_grid.npz` and
leaves `config/` alone."""

import argparse
import logging
from pathlib import Path

from avalanchedb.sed import btnextgen
from avalanchedb.sed.phoenix import file_checksum, save_grid


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("source", nargs="?", type=Path, default=btnextgen.SOURCE_DIR)
    parser.add_argument("--cache-only", action="store_true")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("avalanchedb.sed.btnextgen").setLevel(logging.WARNING)

    grid = btnextgen.build_grid(arguments.source)
    print(
        f"{len(grid.mh)} [M/H] x {len(grid.logg)} log g x {len(grid.teff)} Teff x {len(grid.wave_um)} bins;"
        f" Teff {grid.teff[0]:.0f}-{grid.teff[-1]:.0f} K; {int(grid.filled.sum())} nodes filled in",
        flush=True,
    )
    path = btnextgen.CACHE_PATH if arguments.cache_only else btnextgen.SHIPPED_PATH
    save_grid(grid, path)
    print(f"wrote {path} ({path.stat().st_size / 1e6:.1f} MB)")
    if not arguments.cache_only:
        btnextgen.SHIPPED_CHECKSUM_PATH.write_text(f"{file_checksum(path)}  {path.name}\n")
        print(f"wrote {btnextgen.SHIPPED_CHECKSUM_PATH}")


if __name__ == "__main__":
    main()
