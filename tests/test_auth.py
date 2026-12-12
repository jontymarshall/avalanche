import pytest

from avalanchedb import auth, serve


def test_a_token_is_found_by_its_hash_and_nothing_else_matches() -> None:
    token = auth.new_token()
    tokens = auth.parse_tokens(f"ana:{auth.hash_token(token)}, bo:{auth.hash_token('other')}")
    assert auth.who_is(token, tokens) == "ana" and auth.who_is("other", tokens) == "bo"
    assert (
        auth.who_is("nope", tokens) is None
        and auth.who_is(None, tokens) is None
        and auth.who_is("", tokens) is None
    )
    assert auth.who_is(token, {}) is None
    assert len({auth.new_token() for _ in range(50)}) == 50  # random


def test_the_token_setting_is_checked() -> None:
    assert auth.parse_tokens(None) == {} and auth.parse_tokens(" , ") == {}
    for bad in ("ana", "ana:abc", ":" + "0" * 64, "ana:" + "z" * 64):
        with pytest.raises(ValueError, match="AVALANCHEDB_API_TOKENS"):
            auth.parse_tokens(bad)
    assert auth.parse_tokens("a:b:" + "A" * 64) == {
        "a" * 64: "a:b"
    }  # names may hold colons; hashes are lower-cased


def test_the_command_prints_a_token_and_its_entry(capsys) -> None:  # noqa: ANN001
    assert auth.main(["new", "ana"]) == 0
    lines = capsys.readouterr().out.split()
    token = lines[lines.index("ana):") + 1]
    entry = lines[-1]
    assert entry == f"ana:{auth.hash_token(token)}"
    assert auth.main(["new", "a,b"]) == 2 and auth.main([]) == 2


def test_the_server_refuses_to_listen_openly_without_tokens(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("AVALANCHEDB_API_TOKENS", raising=False)
    monkeypatch.delenv("AVALANCHEDB_ALLOW_OPEN", raising=False)
    assert not serve.open_to_network("127.0.0.1") and not serve.open_to_network("localhost")
    assert serve.open_to_network("0.0.0.0")
    monkeypatch.setenv("AVALANCHEDB_ALLOW_OPEN", "1")
    assert not serve.open_to_network("0.0.0.0")
    monkeypatch.delenv("AVALANCHEDB_ALLOW_OPEN")
    monkeypatch.setenv("AVALANCHEDB_API_TOKENS", f"ana:{auth.hash_token('t')}")
    assert not serve.open_to_network("0.0.0.0")
    monkeypatch.setenv("AVALANCHEDB_HOST", "0.0.0.0")
    monkeypatch.setenv("AVALANCHEDB_API_TOKENS", "")
    assert serve.open_to_network("0.0.0.0", has_accounts=False) and not serve.open_to_network(
        "0.0.0.0", has_accounts=True
    )
    monkeypatch.setattr(serve, "accounts_set_up", lambda: False)  # not the real database
    assert serve.main([]) == 1


# --- accounts, passwords and session tokens ---


def test_passwords_are_salted_and_checked() -> None:
    first, second = auth.hash_password("correct horse battery"), auth.hash_password("correct horse battery")
    assert first != second  # a new salt each time
    assert auth.check_password("correct horse battery", first)
    assert not auth.check_password("wrong password!", first)
    assert not auth.check_password("x", "not a hash")


def test_session_tokens_are_signed_and_expire() -> None:
    token = auth.make_session_token("ana", "secret", hours=1, now=1000.0)
    assert auth.username_from_session_token(token, "secret", now=1500.0) == "ana"
    assert auth.username_from_session_token(token, "secret", now=1000.0 + 3601) is None  # expired
    assert auth.username_from_session_token(token, "another secret", now=1500.0) is None
    tampered = token.replace(token.split(".")[0], auth.make_session_token("bob", "x").split(".")[0])
    assert auth.username_from_session_token(tampered, "secret", now=1500.0) is None
    assert (
        auth.username_from_session_token("rubbish", "secret") is None
        and auth.username_from_session_token(None, "s") is None
    )


def test_accounts_are_made_and_authenticated(session) -> None:
    assert not auth.accounts_exist(session)
    auth.add_user(session, "ana", "long enough password", "admin")
    assert auth.accounts_exist(session)
    assert auth.authenticate(session, "ana", "long enough password").role == "admin"
    assert auth.authenticate(session, "ana", "wrong password") is None
    assert auth.authenticate(session, "nobody", "long enough password") is None
    principal = auth.principal_for_user(session, "ana")
    assert principal.allows("user") and principal.allows("admin") and not auth.GUEST.allows("user")
    session.scalars(auth.select(auth.User)).first().disabled = True  # a disabled account is refused at once
    assert auth.authenticate(session, "ana", "long enough password") is None
    assert auth.principal_for_user(session, "ana") is None


def test_bad_accounts_are_refused(session) -> None:
    import pytest

    auth.add_user(session, "ana", "long enough password")
    good = "long enough password"
    for name, password, role in [
        ("ana", good, "user"),
        ("b.c", good, "user"),
        ("bob", "short", "user"),
        ("bob", good, "root"),
    ]:
        with pytest.raises(ValueError):
            auth.add_user(session, name, password, role)
