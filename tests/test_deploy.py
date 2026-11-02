from pathlib import Path

import pytest
import requests
import yaml

from stardb import serve
from stardb.ingest import vizier

ROOT = Path(__file__).resolve().parents[1]


def test_the_servers_listen_where_the_environment_says(monkeypatch) -> None:  # noqa: ANN001
    for name in ("STARDB_HOST", "STARDB_API_PORT", "STARDB_DASH_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert (serve.bind_host(), serve.api_port(), serve.dash_port()) == ("127.0.0.1", 8000, 8050)
    monkeypatch.setenv("STARDB_HOST", "0.0.0.0")
    monkeypatch.setenv("STARDB_API_PORT", "9000")
    monkeypatch.setenv("STARDB_DASH_PORT", "9050")
    assert (serve.bind_host(), serve.api_port(), serve.dash_port()) == ("0.0.0.0", 9000, 9050)
    monkeypatch.setenv("STARDB_HOST", "")  # an empty value (compose passes one) means the default
    assert serve.bind_host() == "127.0.0.1"


class Reply:
    def __init__(self, status: int) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise requests.HTTPError(str(self.status))


def test_the_health_check_needs_both_servers(monkeypatch) -> None:  # noqa: ANN001
    asked: list[str] = []

    def dashboard_refuses(url: str, timeout: float) -> Reply:
        asked.append(url)
        if ":8050" in url:
            raise requests.ConnectionError("refused")
        return Reply(200)

    monkeypatch.setattr(serve.requests, "get", dashboard_refuses)
    assert serve.check() == 1
    assert asked == ["http://127.0.0.1:8000/health", "http://127.0.0.1:8050/"]
    monkeypatch.setattr(serve.requests, "get", lambda url, timeout: Reply(200))
    assert serve.check() == 0
    monkeypatch.setattr(serve.requests, "get", lambda url, timeout: Reply(500))
    assert serve.check() == 1  # an error answer counts as down


def test_an_empty_vizier_server_setting_means_the_default(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("STARDB_VIZIER_SERVER", "")
    assert vizier._servers() == [vizier.DEFAULT_VIZIER_SERVER]
    monkeypatch.setenv("STARDB_VIZIER_SERVER", "a.example, b.example")
    assert vizier._servers() == ["a.example", "b.example"]


# --- the container files name things that exist ---


def test_the_dockerfile_copies_only_paths_that_exist_and_runs_the_server() -> None:
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copied = [line.split()[1:-1] for line in lines if line.startswith("COPY ") and "--from" not in line]
    for sources in copied:
        for source in sources:
            assert (ROOT / source).exists(), source
    text = "\n".join(lines)
    assert 'CMD ["python", "-m", "stardb.serve"]' in text and 'stardb.serve", "check"' in text
    assert "STARDB_HOST=0.0.0.0" in text and "STARDB_DB=/app/data/stardb.sqlite" in text


def test_the_dockerfile_pins_the_same_uv_as_the_lock_file_was_made_with() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "uv:0." in text and "--frozen" in text and (ROOT / "uv.lock").exists()


def test_compose_publishes_on_this_machine_only_and_mounts_the_data() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    service = compose["services"]["stardb"]
    assert all(port.startswith("127.0.0.1:") for port in service["ports"])
    assert "./data:/app/data" in service["volumes"]
    assert {"STARDB_SIMBAD_SERVER", "STARDB_VIZIER_SERVER", "ADS_API_TOKEN"} <= set(service["environment"])


@pytest.mark.parametrize("pattern", ["data", ".venv", "*.sqlite"])
def test_the_image_leaves_out_the_data_and_the_virtual_environment(pattern: str) -> None:
    assert pattern in (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
