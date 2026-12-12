"""Write config/reasons_table.csv from the REASONS pickled DataFrame (needed only when the table changes).

uv run python scripts/export_reasons.py <path to the REASONS pickle>
"""

import sys

from avalanchedb.ingest.reasons import DEFAULT_REASONS_PATH, read_reasons, write_reasons_csv

if __name__ == "__main__":
    frame = read_reasons(sys.argv[1])
    write_reasons_csv(frame)
    print(f"wrote {len(frame)} targets to {DEFAULT_REASONS_PATH}")
