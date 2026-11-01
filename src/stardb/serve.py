"""Run the API and the dashboard together: `uv run python -m stardb.serve`.

The API listens on STARDB_API_PORT (default 8000) and the dashboard on STARDB_DASH_PORT (default 8050),
both on 127.0.0.1. STARDB_DB points both at another SQLite file. Stop with Ctrl+C.
"""

import os
import threading
import time

import uvicorn

from stardb.api import create_default_app
from stardb.dashboard.app import create_dash_app
from stardb.dashboard.client import ApiClient


def main() -> None:
    api_port = int(os.environ.get("STARDB_API_PORT", "8000"))
    dash_port = int(os.environ.get("STARDB_DASH_PORT", "8050"))
    server = uvicorn.Server(
        uvicorn.Config(create_default_app(), host="127.0.0.1", port=api_port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:  # wait until the API answers before the page is served
        time.sleep(0.1)
    print(f"API:       http://127.0.0.1:{api_port}/docs\nDashboard: http://127.0.0.1:{dash_port}/")
    create_dash_app(ApiClient(f"http://127.0.0.1:{api_port}")).run(
        host="127.0.0.1", port=dash_port, debug=False
    )


if __name__ == "__main__":
    main()
