"""Fill config/filters/ with the filters that config/filters.yaml names.

    uv run python scripts/fetch_filters.py            download what is missing (SVO), build ALMA and IRS
    uv run python scripts/fetch_filters.py --force    download everything again

Filters already in the library are left alone. A filter SVO cannot supply is reported at the end and the
script exits with status 1.
"""

import argparse
import sys

from avalanchedb.filters.alma import alma_filters
from avalanchedb.filters.bands import wanted_filters
from avalanchedb.filters.library import FILTER_DIR, load_library, tophat_filter, write_filter
from avalanchedb.filters.svo import FilterNotFoundError, fetch_svo_filter

# Spitzer IRS band-average windows of Chen et al. (2014), after Beichman et al. (2006), in micron
IRS_WINDOWS = {"Spitzer/IRS.13": (8.5, 13.0), "Spitzer/IRS.31": (30.0, 34.0)}


def built_here() -> dict[str, object]:
    curves = {curve.name: curve for curve in alma_filters()}
    for name, (low, high) in IRS_WINDOWS.items():
        curves[name] = tophat_filter(
            name, low, high, f"Top hat {low}-{high} micron: Chen et al. (2014) IRS band"
        )
    return curves


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="download filters that are already stored")
    force = parser.parse_args().force
    have = {} if force else load_library()
    local = built_here()
    failed = []
    for name in sorted(wanted_filters() | set(local)):
        if name in have:
            continue
        try:
            curve = local[name] if name in local else fetch_svo_filter(name)
        except FilterNotFoundError as error:
            failed.append(str(error))
            continue
        print(f"wrote {write_filter(curve, FILTER_DIR).name} ({len(curve.wave_um)} points, {curve.detector})")
    for message in failed:
        print("MISSING:", message)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
