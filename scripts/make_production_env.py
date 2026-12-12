"""Write the env file of a public server, with fresh random passwords and signing key.

    python3 scripts/make_production_env.py /etc/avalanche/avalanche.env --domain disks.example.org

The file holds every secret of the deployment, so it must be outside the repository; it is made readable by
its owner only (on Linux) and an existing file is never overwritten. Uses the standard library only, so it
runs on a new server before anything is installed.
"""

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
DOMAIN = re.compile(r"(?!-)[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+")

TEMPLATE = """# Avalanche: settings and secrets of a public server (made by scripts/make_production_env.py).
# Keep this file private and outside the repository. Changing a database password here does not change it in
# an existing database (see docs/DEPLOYMENT.md).
AVALANCHE_DOMAIN={domain}
POSTGRES_PASSWORD={owner}
APP_DB_PASSWORD={app}
READONLY_DB_PASSWORD={readonly}
AVALANCHEDB_SECRET_KEY={secret}

# on: programs may call the API under https://{domain}/api/
AVALANCHE_PUBLIC_API=off
# API tokens (admins) for programs: name:sha256, comma-separated (python -m avalanchedb.auth new <name>)
AVALANCHEDB_API_TOKENS=

# where the daily database dumps go; copy them off the server
AVALANCHE_BACKUP_DIR=/var/backups/avalanche
BACKUP_KEEP_DAYS=14

# NASA ADS token, for downloading paper PDFs (optional)
ADS_API_TOKEN=
"""


def env_text(domain: str) -> str:
    """The file's content for this domain, with new random secrets (letters, digits, - and _ only, so they
    can be put into database addresses as they are)."""
    if not DOMAIN.fullmatch(domain):
        raise ValueError(f"{domain!r} is not a domain name (like disks.example.org)")
    return TEMPLATE.format(
        domain=domain,
        owner=secrets.token_urlsafe(32),
        app=secrets.token_urlsafe(32),
        readonly=secrets.token_urlsafe(32),
        secret=secrets.token_urlsafe(48),
    )


def write_env(path: Path, domain: str) -> None:
    """Make the file. Raises ValueError for a place inside the repository, FileExistsError if it is there."""
    path = path.resolve()
    if path.is_relative_to(REPOSITORY):
        raise ValueError(f"keep the secrets outside the repository ({REPOSITORY})")
    text = env_text(domain)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", type=Path, help="the file to make, outside the repository")
    parser.add_argument("--domain", required=True, help="the site's name, e.g. disks.example.org")
    arguments = parser.parse_args(argv)
    try:
        write_env(arguments.path, arguments.domain)
    except (ValueError, OSError) as error:
        print(f"not written: {error}")
        return 1
    print(f"wrote {arguments.path} (secrets inside: keep it private)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
