"""Run the dashboard: `uv run python -m stardb.dashboard` (API at STARDB_API_URL, default http://127.0.0.1:8000)."""

import os

from stardb.dashboard.app import create_dash_app

if __name__ == "__main__":
    create_dash_app().run(host="127.0.0.1", port=int(os.environ.get("STARDB_DASH_PORT", "8050")), debug=False)
