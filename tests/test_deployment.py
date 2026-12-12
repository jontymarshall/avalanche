"""What a public copy relies on: public mode, sign-in limits, sessions and the deploy files."""

import importlib.util
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from avalanchedb import auth, deployment, serve
from avalanchedb.api import create_app, create_default_app
from avalanchedb.dashboard.app import create_dash_app
from avalanchedb.dashboard.client import ApiClient, _part
from avalanchedb.db import init_db, make_engine, make_session_factory

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "a long enough password"
SECRET = "s" * 40


@pytest.fixture
def factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    return make_session_factory(engine)


def add(factory, name="ana", role="admin"):
    with factory() as session:
        auth.add_user(session, name, PASSWORD, role)


def client_for(factory, **kwargs):
    return TestClient(create_app(factory, secret=SECRET, **kwargs))


def sign_in(client, name="ana", password=PASSWORD):
    return client.post("/auth/login", json={"username": name, "password": password})


# --- public mode ----------------------------------------------------------------------------------------


def test_public_problems(monkeypatch):
    monkeypatch.delenv("AVALANCHEDB_SECRET_KEY", raising=False)
    monkeypatch.setenv("AVALANCHEDB_ALLOW_OPEN", "1")
    assert len(deployment.public_problems(False)) == 3
    monkeypatch.setenv("AVALANCHEDB_SECRET_KEY", SECRET)
    monkeypatch.setenv("AVALANCHEDB_ALLOW_OPEN", "0")
    assert deployment.public_problems(True) == []


def test_a_public_api_is_never_open_and_has_no_docs(factory):
    client = client_for(factory, public=True)  # no accounts, no tokens
    assert client.get("/health").json()["writes"] == "login"
    assert client.post("/jobs", json={"action": "fetch", "name": "HD 1"}).status_code == 401
    assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404
    local = client_for(factory)
    assert local.get("/health").json()["writes"] == "open" and local.get("/docs").status_code == 200


def test_a_public_server_refuses_an_unsafe_start(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AVALANCHEDB_DB", str(tmp_path / "new.sqlite"))
    monkeypatch.setenv("AVALANCHEDB_PUBLIC", "1")
    monkeypatch.setenv("AVALANCHEDB_SECRET_KEY", SECRET)
    monkeypatch.delenv("AVALANCHEDB_ALLOW_OPEN", raising=False)
    monkeypatch.delenv("AVALANCHEDB_API_TOKENS", raising=False)
    with pytest.raises(RuntimeError, match="make an account"):
        create_default_app()
    assert serve.main([]) == 1 and "make an account" in capsys.readouterr().out


def test_proxy_headers_are_trusted_only_in_public_mode(monkeypatch):
    monkeypatch.delenv("AVALANCHEDB_PUBLIC", raising=False)
    assert serve.proxy_settings() == ({}, {})
    monkeypatch.setenv("AVALANCHEDB_PUBLIC", "1")
    api_settings, dashboard_settings = serve.proxy_settings()
    assert api_settings["forwarded_allow_ips"] == "*" and dashboard_settings["trusted_proxy"] == "*"


@pytest.mark.parametrize("public", ["0", "1"])
def test_sign_in_cookie_flags(monkeypatch, public):
    monkeypatch.setenv("AVALANCHEDB_PUBLIC", public)
    config = create_dash_app(ApiClient("http://127.0.0.1:1")).server.config
    assert config["SESSION_COOKIE_SAMESITE"] == "Lax" and config["SESSION_COOKIE_HTTPONLY"]
    assert config["SESSION_COOKIE_SECURE"] is (public == "1")


def test_requests_from_one_address_are_limited(monkeypatch):
    monkeypatch.setenv("AVALANCHEDB_PUBLIC", "1")
    monkeypatch.setenv("AVALANCHEDB_RATE_LIMIT", "2")
    server = create_dash_app(ApiClient("http://127.0.0.1:1")).server
    visitor, another = {"REMOTE_ADDR": "203.0.113.5"}, {"REMOTE_ADDR": "203.0.113.6"}
    with server.test_client() as client:
        codes = [client.get("/", environ_base=visitor).status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        assert client.get("/", environ_base=another).status_code == 200
        assert all(client.get("/").status_code == 200 for _ in range(5))  # this machine: the health check


def test_the_api_limits_addresses_too(factory, monkeypatch):
    monkeypatch.setenv("AVALANCHEDB_RATE_LIMIT", "2")
    client = client_for(factory, public=True)  # the test client's address is not this machine's
    assert [client.get("/health").status_code for _ in range(3)] == [200, 200, 429]


# --- sign-in ------------------------------------------------------------------------------------------


def test_sliding_window_forgets_and_stays_small():
    window = deployment.SlidingWindow(2, 60)
    assert window.add("a", now=0) and window.add("a", now=1) and not window.add("a", now=2)
    assert window.add("a", now=61)
    for number in range(deployment.MAX_TRACKED_KEYS + 5):
        window.add(str(number), now=100)
    assert len(window._events) == deployment.MAX_TRACKED_KEYS


def test_login_throttle_counts_pairs_addresses_and_names():
    throttle = deployment.LoginThrottle(per_name_and_address=2, per_address=4, per_name=3)
    assert throttle.attempt("ana", "A") and throttle.attempt("ana", "A") and not throttle.attempt("ana", "A")
    assert throttle.attempt("ana", "B")  # someone else's guessing does not lock ana out from elsewhere
    assert not throttle.attempt("ana", "C")  # until it is spread widely
    assert throttle.attempt("bo", "A")  # the fourth from this address
    assert not throttle.attempt("cy", "A")  # one address trying many names


def test_successful_sign_ins_do_not_use_up_the_limits():
    throttle = deployment.LoginThrottle(per_name_and_address=2, per_address=3, per_name=3)
    for _ in range(20):
        assert throttle.attempt("ana", "A")
        throttle.succeeded("ana", "A")


def test_spaces_around_a_name_do_not_reset_the_count(factory):
    add(factory)
    client = client_for(factory)
    for padding in range(5):
        assert sign_in(client, "ana" + " " * padding, "wrong password!").status_code == 401
    assert sign_in(client, "  ana  ").status_code == 429


def test_a_password_change_ends_the_sessions(factory):
    add(factory)
    client = client_for(factory)
    token = sign_in(client).json()["token"]
    header = {"Authorization": f"Bearer {token}"}
    assert client.get("/auth/me", headers=header).json()["name"] == "ana"
    with factory() as session:
        user = session.query(auth.User).one()
        user.password_hash = auth.hash_password("another long password")
        session.commit()
    assert client.get("/auth/me", headers=header).status_code == 401
    forged = {"Authorization": f"Bearer {auth.make_session_token('ana', SECRET)}"}  # without the account key
    assert client.get("/auth/me", headers=forged).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": "Bearer !!.1.x"}).status_code == 401


def test_names_cannot_change_the_api_address():
    assert _part("HD 1/../jobs?x=1#y") == "HD%201%2F..%2Fjobs%3Fx%3D1%23y"


# --- the deploy files -----------------------------------------------------------------------------------


def production() -> dict:
    return yaml.safe_load((ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))


def test_only_the_proxy_is_published():
    services = production()["services"]
    assert [name for name, service in services.items() if "ports" in service] == ["proxy"]
    assert services["db"]["networks"] == ["back"] and production()["networks"]["back"]["internal"]


def test_the_public_app_is_closed_and_has_no_secrets_written_in():
    services = production()["services"]
    environment = services["avalanchedb"]["environment"]
    assert environment["AVALANCHEDB_PUBLIC"] == "1" and environment["AVALANCHEDB_ALLOW_OPEN"] == "0"
    for service in services.values():
        for key, value in service.get("environment", {}).items():
            if "PASSWORD" in key or "SECRET" in key:
                assert str(value).startswith("${"), key
            if key.startswith("DATABASE_URL"):
                assert ":${" in value, key
    # requests read through a role that cannot write, and neither app container owns the schema
    assert "avalanchedb_readonly:" in environment["DATABASE_URL_READONLY"]
    for name in ("avalanchedb", "worker"):
        assert services[name]["environment"]["DATABASE_URL"].startswith("postgresql://avalanchedb_app:")


def env_script():
    spec = importlib.util.spec_from_file_location("make_env", ROOT / "scripts" / "make_production_env.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_env_file_is_made_once_outside_the_repository(tmp_path):
    script = env_script()
    path = tmp_path / "secrets" / "avalanche.env"
    assert script.main([str(path), "--domain", "disks.example.org"]) == 0
    values = dict(
        line.split("=", 1) for line in path.read_text().splitlines() if line and not line.startswith("#")
    )
    secrets = [values[k] for k in ("POSTGRES_PASSWORD", "APP_DB_PASSWORD", "READONLY_DB_PASSWORD")]
    assert len(set(secrets)) == 3 and len(values["AVALANCHEDB_SECRET_KEY"]) >= deployment.MIN_SECRET_LENGTH
    before = path.read_text()
    assert script.main([str(path), "--domain", "disks.example.org"]) == 1 and path.read_text() == before
    assert script.main([str(ROOT / "deploy" / "x.env"), "--domain", "disks.example.org"]) == 1
    assert script.main([str(tmp_path / "y.env"), "--domain", "not a domain"]) == 1
    assert not (ROOT / "deploy" / "x.env").exists()
