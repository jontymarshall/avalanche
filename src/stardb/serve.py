"""Run the API and the dashboard together: `uv run python -m stardb.serve` (also what the Docker image runs).

The API listens on STARDB_API_PORT (default 8000) and the dashboard on STARDB_DASH_PORT (default 8050), both
on STARDB_HOST (default 127.0.0.1; the Docker image sets 0.0.0.0). STARDB_DB points both at another SQLite
file. The dashboard is served by waitress. Stop with Ctrl+C.

Visitors are guests, users or administrators (`stardb.auth`): make accounts with
`python -m stardb.auth add-user <name> <user|admin>` and set STARDB_SECRET_KEY (it signs the sign-in cookies;
a random one is made each start otherwise). Listening on an address other than this machine's own with no
accounts and no API tokens is refused, unless STARDB_ALLOW_OPEN=1 (the Docker setup, whose published ports
are local).

`python -m stardb.serve check` asks both servers whether they answer and exits with 0 if they do (the Docker
health check). The API process owns the jobs (stored in the database), so run exactly one copy of it.
"""

import os
import sys
import threading
import time

import requests
import uvicorn
import waitress

from stardb.api import create_default_app
from stardb.auth import tokens_from_environment
from stardb.dashboard.app import create_dash_app
from stardb.dashboard.client import ApiClient

DASHBOARD_THREADS = 8


def api_port() -> int:
    return int(os.environ.get("STARDB_API_PORT", "8000"))


def dash_port() -> int:
    return int(os.environ.get("STARDB_DASH_PORT", "8050"))


def bind_host() -> str:
    """The address both servers listen on (STARDB_HOST, default 127.0.0.1)."""
    return os.environ.get("STARDB_HOST") or "127.0.0.1"


def accounts_set_up() -> bool:
    """True if the database already has an account."""
    from stardb.auth import accounts_exist
    from stardb.db import database_url, init_db, make_engine, make_session_factory

    engine = make_engine(database_url())
    init_db(engine)
    with make_session_factory(engine)() as session:
        return accounts_exist(session)


def open_to_network(host: str, has_accounts: bool = False) -> bool:
    """True if the servers would listen beyond this machine while anyone could be an administrator."""
    local = host in ("127.0.0.1", "localhost", "::1")
    closed = has_accounts or bool(tokens_from_environment())
    return not local and not closed and os.environ.get("STARDB_ALLOW_OPEN") != "1"


def check(timeout: float = 5.0) -> int:
    """0 if the API answers /health and the dashboard its home page, else 1 (the reason is printed)."""
    urls = {
        "API": f"http://127.0.0.1:{api_port()}/health",
        "dashboard": f"http://127.0.0.1:{dash_port()}/",
    }
    for name, url in urls.items():
        try:
            requests.get(url, timeout=timeout).raise_for_status()
        except requests.RequestException as error:
            print(f"{name} not answering at {url}: {error.__class__.__name__}")
            return 1
    print("API and dashboard are answering")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["check"]:
        return check()
    host = bind_host()
    if open_to_network(host, accounts_set_up()):
        print(
            f"refusing to listen on {host} with no accounts and no API tokens: "
            "anyone would be an administrator. "
            "Make an account (python -m stardb.auth add-user <name> admin), "
            "or set STARDB_ALLOW_OPEN=1 if the port is reachable only by you."
        )
        return 1
    server = uvicorn.Server(
        uvicorn.Config(create_default_app(), host=host, port=api_port(), log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:  # wait until the API answers before the page is served
        time.sleep(0.1)
    print(f"API:       http://{host}:{api_port()}/docs\nDashboard: http://{host}:{dash_port()}/")
    # the dashboard talks to the API in this process by loopback, whatever address it listens on
    app = create_dash_app(ApiClient(f"http://127.0.0.1:{api_port()}"))
    waitress.serve(app.server, host=host, port=dash_port(), threads=DASHBOARD_THREADS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
