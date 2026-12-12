"""Run the dashboard: `uv run python -m avalanchedb.dashboard` (API at AVALANCHEDB_API_URL, default http://127.0.0.1:8000)."""

import os

from avalanchedb.dashboard.app import create_dash_app

if __name__ == "__main__":
    create_dash_app().run(
        host="127.0.0.1", port=int(os.environ.get("AVALANCHEDB_DASH_PORT", "8050")), debug=False
    )
