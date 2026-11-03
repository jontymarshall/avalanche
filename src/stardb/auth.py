"""API tokens for the endpoints that start jobs (fetch, refresh, fit).

Tokens are long random strings. The server keeps only their SHA-256, in the environment variable
STARDB_API_TOKENS as `name:hash` entries separated by commas, so a leaked environment or log does not
reveal a usable token. Make one with

    uv run python -m stardb.auth new <name>

which prints the token (give it to that person or program; it is not stored anywhere) and the entry to add
to STARDB_API_TOKENS. A client sends it as `Authorization: Bearer <token>`.
With no tokens configured the API is open, which is only fine on a machine nobody else can reach.
"""

import hashlib
import hmac
import os
import secrets
import sys

TOKENS_VARIABLE = "STARDB_API_TOKENS"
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


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] != "new" or ":" in argv[1] or "," in argv[1]:
        print("usage: python -m stardb.auth new <name>   (the name has no ':' or ',')")
        return 2
    token = new_token()
    print(f"token (shown once, give it to {argv[1]}):\n  {token}")
    print(f"add this entry to {TOKENS_VARIABLE} (comma-separated):\n  {argv[1]}:{hash_token(token)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
