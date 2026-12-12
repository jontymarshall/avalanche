"""Move this machine's avalanchedb from the SQLite file to PostgreSQL (in Docker), once.

    uv run python scripts/switch_to_postgres.py

Stop the app first and start Docker Desktop. The script:
1. puts a random database password in `.env` (kept if one is there already);
2. starts the `db` container (the first time, Docker downloads the PostgreSQL image);
3. creates the tables and copies `data/avalanchedb.sqlite` and its job history, comparing row counts;
4. writes `data/database.url`, which the app, the worker and the scripts then use;
5. starts the daily backup into `./backups`.

The SQLite file is left as it is. To go back, delete `data/database.url` (changes made since stay behind).
"""

import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from avalanchedb import db

ROOT = Path(__file__).resolve().parents[1]
API_PORT = 8000


def password_from_env_file(env_file: Path) -> str:
    """The POSTGRES_PASSWORD in `env_file`, adding a random one if there is none."""
    text = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    for line in text.splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "POSTGRES_PASSWORD" and value.strip():
            return value.strip().strip("\"'")
    password = secrets.token_hex(24)
    separator = "" if not text or text.endswith("\n") else "\n"
    env_file.write_text(f"{text}{separator}POSTGRES_PASSWORD={password}\n", encoding="utf-8")
    return password


def local_url(password: str, port: str = "5432") -> str:
    """The address of the `db` container as seen from this machine."""
    return f"postgresql://avalanchedb:{quote(password, safe='')}@127.0.0.1:{port}/avalanchedb"


def app_is_running() -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", API_PORT)) == 0


def run(command: list[str], environment: dict[str, str] | None = None) -> None:
    """Run a step in the project folder; stop the script if it fails."""
    if subprocess.run(command, cwd=ROOT, env=environment, check=False).returncode != 0:
        raise SystemExit(f"stopped: `{' '.join(command[:6])}` failed. The app still uses the SQLite file.")


def main() -> int:
    if db.LOCAL_URL_FILE.exists():
        print(f"already switched: {db.LOCAL_URL_FILE} exists")
        return 0
    if os.environ.get("DATABASE_URL") or os.environ.get("AVALANCHEDB_DB"):
        print("unset DATABASE_URL and AVALANCHEDB_DB first: they override what this script sets up")
        return 2
    if not db.DEFAULT_DB_PATH.exists():
        print(f"no database at {db.DEFAULT_DB_PATH}")
        return 2
    if app_is_running():
        print(f"something is listening on port {API_PORT}: stop the app first, so no change is lost")
        return 2
    run(["docker", "info", "--format", "Docker {{.ServerVersion}}"])
    password = password_from_env_file(ROOT / ".env")
    port = os.environ.get("AVALANCHEDB_DB_PORT", "5432")
    compose = ["docker", "compose", "--profile", "postgres"]
    run([*compose, "up", "-d", "--wait", "db"])
    url = local_url(password, port)
    environment = {**os.environ, "DATABASE_URL": url}
    run([sys.executable, "-m", "avalanchedb.migrate", "upgrade"], environment)
    run([sys.executable, "scripts/sqlite_to_postgres.py", str(db.DEFAULT_DB_PATH)], environment)
    db.LOCAL_URL_FILE.write_text(url + "\n", encoding="utf-8")
    run([*compose, "up", "-d", "backup"])
    print("done: the app now uses PostgreSQL. Start it as before: uv run python -m avalanchedb.serve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
