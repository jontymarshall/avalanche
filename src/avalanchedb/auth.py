"""Who may do what: roles, accounts with passwords, session tokens and API tokens.

Three roles, in order: **guest** (no sign-in: look up single stars, and use the predefined surveys on the
sample page), **user** (an account: also free filters, name lists, batch queries of stored stars and
downloads) and **admin** (also fetch, refresh, re-fit and ingest, and the Administration page).
Accounts live in the `users` table with a salted scrypt hash of the password; make them with

    uv run python -m avalanchedb.auth add-user <name> <user|admin>

A sign-in (`POST /auth/login`) returns a session token: the name and an expiry signed with
AVALANCHEDB_SECRET_KEY and the account's password hash (HMAC-SHA256), sent as `Authorization: Bearer <token>`.
The role is read from the account on every request, so a disabled or demoted account loses its access at once,
and a changed password ends the account's sessions. Without
AVALANCHEDB_SECRET_KEY a random key is made at start-up and sessions end when the server restarts.

API tokens (below) remain for programs: each is an admin. With no accounts and no tokens the API is open
(everyone is an admin), which is only fine on a machine nobody else can reach.

API tokens for the endpoints that start jobs (fetch, refresh, fit).

Tokens are long random strings. The server keeps only their SHA-256, in the environment variable
AVALANCHEDB_API_TOKENS as `name:hash` entries separated by commas, so a leaked environment or log does not
reveal a usable token. Make one with

    uv run python -m avalanchedb.auth new <name>

which prints the token (give it to that person or program; it is not stored anywhere) and the entry to add
to AVALANCHEDB_API_TOKENS. A client sends it as `Authorization: Bearer <token>`.
With no tokens configured the API is open, which is only fine on a machine nobody else can reach.
"""

import base64
import getpass
import hashlib
import hmac
import os
import secrets
import sys
import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.models import User

TOKENS_VARIABLE = "AVALANCHEDB_API_TOKENS"
TOKEN_BYTES = 32  # 256 bits: a fast hash is enough for a random secret this long


def hash_token(token: str) -> str:
    """SHA-256 of a token, as hex."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    """A fresh random token."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def parse_tokens(text: str | None) -> dict[str, str]:
    """`name:hash,name2:hash2` as {hash: name}. Raises ValueError for a malformed entry."""
    tokens: dict[str, str] = {}
    for entry in (text or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, _, digest = entry.rpartition(":")
        if not name or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
            raise ValueError(f"{TOKENS_VARIABLE} entries look like name:<sha256 hex>; got {entry[:20]!r}")
        tokens[digest.lower()] = name
    return tokens


def tokens_from_environment() -> dict[str, str]:
    """The configured tokens ({hash: name}); empty when the variable is unset."""
    return parse_tokens(os.environ.get(TOKENS_VARIABLE))


def who_is(token: str | None, tokens: dict[str, str]) -> str | None:
    """The name a token belongs to, or None if it matches none (compared in constant time)."""
    if not token:
        return None
    digest = hash_token(token)
    found = None
    for known, name in tokens.items():  # no early exit: the time does not depend on which one matches
        if hmac.compare_digest(digest, known):
            found = name
    return found


ROLES = ("guest", "user", "admin")  # least to most access
SESSION_HOURS = 12
SECRET_VARIABLE = "AVALANCHEDB_SECRET_KEY"
MIN_PASSWORD_LENGTH = 10
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


@dataclass(frozen=True)
class Principal:
    """Who is asking: a name ("guest" when nobody signed in) and a role."""

    name: str
    role: str

    def allows(self, needed: str) -> bool:
        """True if this role is `needed` or higher."""
        return ROLES.index(self.role) >= ROLES.index(needed)


GUEST = Principal("guest", "guest")


def hash_password(password: str) -> str:
    """A salted scrypt hash of the password, as text that carries its own parameters."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    """True if `password` matches a hash made by `hash_password` (compared in constant time)."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate.hex(), digest)


def make_secret() -> str:
    """The signing key: AVALANCHEDB_SECRET_KEY, else a random one (sessions then end with the process)."""
    return os.environ.get(SECRET_VARIABLE) or secrets.token_hex(32)


def _sign(secret: str, text: str) -> str:
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()


def make_session_token(
    username: str, secret: str, hours: float = SESSION_HOURS, now: float | None = None
) -> str:
    """A signed token for `username` that expires after `hours`."""
    name = base64.urlsafe_b64encode(username.encode()).decode().rstrip("=")
    expires = int((time.time() if now is None else now) + hours * 3600)
    body = f"{name}.{expires}"
    return f"{body}.{_sign(secret, body)}"


def username_from_session_token(token: str | None, secret: str, now: float | None = None) -> str | None:
    """The user name in a valid, unexpired session token, else None."""
    try:
        name, expires, signature = (token or "").split(".")
        if not hmac.compare_digest(signature, _sign(secret, f"{name}.{expires}")):
            return None
        if int(expires) < (time.time() if now is None else now):
            return None
        return base64.urlsafe_b64decode(name + "=" * (-len(name) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None


def account_key(secret: str, user: User) -> str:
    """The key that signs one account's sessions. It depends on the password hash, so changing a password
    ends every session signed before it."""
    return _sign(secret, f"account:{user.password_hash}")


def make_account_session_token(user: User, secret: str) -> str:
    """A session token for a signed-in account."""
    return make_session_token(user.username, account_key(secret, user))


def principal_for_session(session: Session, token: str | None, secret: str) -> Principal | None:
    """The principal a session token belongs to, or None if it is forged, expired, from before a password
    change, or for an account that is gone or disabled."""
    try:
        name = (token or "").split(".")[0]
        claimed = base64.urlsafe_b64decode(name + "=" * (-len(name) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    user = session.scalars(select(User).where(User.username == claimed)).first()
    if user is None or username_from_session_token(token, account_key(secret, user)) is None:
        return None
    return principal_for_user(session, user.username)


def authenticate(session: Session, username: str, password: str) -> User | None:
    """The enabled account with this name and password, or None. Takes the same time for an unknown name."""
    user = session.scalars(select(User).where(User.username == username.strip())).first()
    stored = user.password_hash if user is not None else hash_password("not a password")
    matches = check_password(password, stored)
    return user if user is not None and matches and not user.disabled else None


def principal_for_user(session: Session, username: str | None) -> Principal | None:
    """The principal of an enabled account, read afresh (a changed role or a disabled account counts)."""
    if not username:
        return None
    user = session.scalars(select(User).where(User.username == username)).first()
    if user is None or user.disabled or user.role not in ROLES:
        return None
    return Principal(user.username, user.role)


def accounts_exist(session: Session) -> bool:
    """True once any account has been made (the API then stops being open)."""
    return session.scalars(select(User.id).limit(1)).first() is not None


def add_user(session: Session, username: str, password: str, role: str = "user") -> User:
    """Make an account. Raises ValueError for a bad name, role or short password, or a name already taken."""
    username = username.strip()
    if not username or len(username) > 100 or not username.isprintable() or "." in username:
        raise ValueError("a user name is 1 to 100 printable characters without a '.'")
    if role not in ("user", "admin"):
        raise ValueError("the role is 'user' or 'admin'")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"the password needs at least {MIN_PASSWORD_LENGTH} characters")
    if session.scalars(select(User).where(User.username == username)).first() is not None:
        raise ValueError(f"the user {username!r} already exists")
    user = User(username=username, password_hash=hash_password(password), role=role)
    session.add(user)
    session.commit()
    return user


USAGE = """usage:
  python -m avalanchedb.auth new <name>                       an API token (an admin; for programs)
  python -m avalanchedb.auth add-user <name> <user|admin>     make an account (asks for the password)
  python -m avalanchedb.auth set-password <name>              change a password (asks for it)
  python -m avalanchedb.auth set-role <name> <user|admin>
  python -m avalanchedb.auth disable-user <name> | enable-user <name>
  python -m avalanchedb.auth list-users"""


def _ask_password() -> str:
    first = getpass.getpass("password: ")
    if first != getpass.getpass("again: "):
        raise ValueError("the two passwords differ")
    return first


def _account_command(argv: list[str]) -> int:
    from avalanchedb.db import database_url, init_db, make_engine, make_session_factory

    engine = make_engine(database_url())
    init_db(engine)
    command = argv[0]
    with make_session_factory(engine)() as session:
        if command == "list-users":
            for user in session.scalars(select(User).order_by(User.username)):
                print(f"{user.username:30} {user.role:6} {'disabled' if user.disabled else ''}")
            return 0
        if len(argv) < 2:
            print(USAGE)
            return 2
        if command == "add-user":
            add_user(session, argv[1], _ask_password(), argv[2] if len(argv) > 2 else "user")
            print(f"made {argv[1]}")
            return 0
        user = session.scalars(select(User).where(User.username == argv[1])).first()
        if user is None:
            print(f"no user {argv[1]!r}")
            return 1
        if command == "set-password":
            password = _ask_password()
            if len(password) < MIN_PASSWORD_LENGTH:
                raise ValueError(f"the password needs at least {MIN_PASSWORD_LENGTH} characters")
            user.password_hash = hash_password(password)
        elif command == "set-role" and len(argv) > 2 and argv[2] in ("user", "admin"):
            user.role = argv[2]
        elif command in ("disable-user", "enable-user"):
            user.disabled = command == "disable-user"
        else:
            print(USAGE)
            return 2
        session.commit()
        print("done")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in (
        "add-user",
        "set-password",
        "set-role",
        "disable-user",
        "enable-user",
        "list-users",
    ):
        try:
            return _account_command(argv)
        except ValueError as error:
            print(error)
            return 1
    if len(argv) != 2 or argv[0] != "new" or ":" in argv[1] or "," in argv[1]:
        print(USAGE + "\n(a token name has no ':' or ',')")
        return 2
    token = new_token()
    print(f"token (shown once, give it to {argv[1]}):" + chr(10) + f"  {token}")
    print(
        f"add this entry to {TOKENS_VARIABLE} (comma-separated):"
        + chr(10)
        + f"  {argv[1]}:{hash_token(token)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
