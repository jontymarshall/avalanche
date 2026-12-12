"""Check config/catalogs.yaml against live VizieR: does each catalog exist, and have the configured columns?

Mirrors hold different subsets of VizieR, so name several (tried in turn, first that answers wins):

    uv run python scripts/verify_catalogs.py vizier.nao.ac.jp vizier.china-vo.org

Without arguments it uses the AVALANCHEDB_VIZIER_SERVER / AVALANCHEDB_VIZIER_SCHEME settings. When mirrors are
given the scheme defaults to http, for networks that block HTTPS to VizieR hosts.
"""

import os
import sys

from avalanchedb.catalogs import load_catalogs
from avalanchedb.ingest.vizier import catalog_columns, missing_columns


def main() -> None:
    if sys.argv[1:]:
        os.environ["AVALANCHEDB_VIZIER_SERVER"] = ",".join(sys.argv[1:])
        os.environ.setdefault("AVALANCHEDB_VIZIER_SCHEME", "http")
    for catalog in load_catalogs():
        if not catalog.columns:
            print(f"{catalog.key:22} skipped (no columns configured)")
            continue
        try:
            available = catalog_columns(catalog)
        except Exception as error:  # noqa: BLE001 - report every failure, keep checking the rest
            print(f"{catalog.key:22} {catalog.vizier_id}: COULD NOT VERIFY - {error}"[:300], flush=True)
            continue
        missing = missing_columns(catalog, available)
        result = "OK" if not missing else f"MISSING {missing}; available: {available}"
        print(f"{catalog.key:22} {catalog.vizier_id}: {result}", flush=True)


if __name__ == "__main__":
    main()
