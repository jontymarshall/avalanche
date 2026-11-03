import pytest

from stardb import auth, serve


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
        with pytest.raises(ValueError, match="STARDB_API_TOKENS"):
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
    monkeypatch.delenv("STARDB_API_TOKENS", raising=False)
    monkeypatch.delenv("STARDB_ALLOW_OPEN", raising=False)
    assert not serve.open_to_network("127.0.0.1") and not serve.open_to_network("localhost")
    assert serve.open_to_network("0.0.0.0")
    monkeypatch.setenv("STARDB_ALLOW_OPEN", "1")
    assert not serve.open_to_network("0.0.0.0")
    monkeypatch.delenv("STARDB_ALLOW_OPEN")
    monkeypatch.setenv("STARDB_API_TOKENS", f"ana:{auth.hash_token('t')}")
    assert not serve.open_to_network("0.0.0.0")
    monkeypatch.setenv("STARDB_HOST", "0.0.0.0")
    monkeypatch.setenv("STARDB_API_TOKENS", "")
    assert serve.main([]) == 1
