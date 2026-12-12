import tomllib
from pathlib import Path

import pytest
import requests
import yaml

from avalanchedb import serve
from avalanchedb.ingest import vizier

ROOT = Path(__file__).resolve().parents[1]


def test_the_servers_listen_where_the_environment_says(monkeypatch) -> None:  # noqa: ANN001
    for name in ("AVALANCHEDB_HOST", "AVALANCHEDB_API_PORT", "AVALANCHEDB_DASH_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert (serve.bind_host(), serve.api_port(), serve.dash_port()) == ("127.0.0.1", 8000, 8050)
    monkeypatch.setenv("AVALANCHEDB_HOST", "0.0.0.0")
    monkeypatch.setenv("AVALANCHEDB_API_PORT", "9000")
    monkeypatch.setenv("AVALANCHEDB_DASH_PORT", "9050")
    assert (serve.bind_host(), serve.api_port(), serve.dash_port()) == ("0.0.0.0", 9000, 9050)
    monkeypatch.setenv("AVALANCHEDB_HOST", "")  # an empty value (compose passes one) means the default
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
    monkeypatch.setenv("AVALANCHEDB_VIZIER_SERVER", "")
    assert vizier._servers() == [vizier.DEFAULT_VIZIER_SERVER]
    monkeypatch.setenv("AVALANCHEDB_VIZIER_SERVER", "a.example, b.example")
    assert vizier._servers() == ["a.example", "b.example"]


# --- the container files name things that exist ---


def test_the_dockerfile_copies_only_paths_that_exist_and_runs_the_server() -> None:
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copied = [line.split()[1:-1] for line in lines if line.startswith("COPY ") and "--from" not in line]
    for sources in copied:
        for source in sources:
            assert (ROOT / source).exists(), source
    text = "\n".join(lines)
    assert 'CMD ["python", "-m", "avalanchedb.serve"]' in text and 'avalanchedb.serve", "check"' in text
    assert "AVALANCHEDB_HOST=0.0.0.0" in text and "AVALANCHEDB_DB=/app/data/avalanchedb.sqlite" in text


def test_the_dockerfile_pins_the_same_uv_as_the_lock_file_was_made_with() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "uv:0." in text and "--frozen" in text and (ROOT / "uv.lock").exists()


def test_compose_publishes_on_this_machine_only_and_mounts_the_data() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    service = compose["services"]["avalanchedb"]
    assert all(port.startswith("127.0.0.1:") for port in service["ports"])
    assert "${AVALANCHEDB_DATA_DIR:-./data}:/app/data" in service["volumes"]
    assert {"AVALANCHEDB_SIMBAD_SERVER", "AVALANCHEDB_VIZIER_SERVER", "ADS_API_TOKEN"} <= set(
        service["environment"]
    )


@pytest.mark.parametrize("pattern", ["data", ".venv", "*.sqlite"])
def test_the_image_leaves_out_the_data_and_the_virtual_environment(pattern: str) -> None:
    assert pattern in (ROOT / ".dockerignore").read_text(encoding="utf-8").split()


def test_the_image_is_built_in_two_stages_from_pinned_bases_and_runs_unprivileged() -> None:
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    bases = [line for line in lines if line.startswith("FROM ")]
    assert len(bases) == 2 and all("@sha256:" in line for line in bases)  # build stage, then the run stage
    run_stage = "\n".join(lines[lines.index(bases[1]) :])
    assert "git" not in run_stage and "USER avalanchedb" in run_stage and "--no-create-home" in run_stage
    assert (
        "HOME=/tmp" in run_stage and "NUMBA_CACHE_DIR=/tmp/numba" in run_stage
    )  # caches go where it can write


def test_the_application_containers_are_hardened_and_the_worker_is_optional() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for name in ("avalanchedb", "worker"):
        service = compose["services"][name]
        assert service["read_only"] is True and service["cap_drop"] == ["ALL"] and service["init"] is True
        assert (
            "no-new-privileges:true" in service["security_opt"]
            and service["pids_limit"]
            and service["mem_limit"]
        )
        assert service["user"].startswith("${AVALANCHEDB_UID") and any(
            m.startswith("/tmp") for m in service["tmpfs"]
        )
    worker = compose["services"]["worker"]
    assert worker["profiles"] == ["worker"] and worker["command"] == ["python", "-m", "avalanchedb.worker"]
    assert (
        worker["healthcheck"]["test"][-2:] == ["avalanchedb.worker", "check"] and worker["stop_grace_period"]
    )
    assert "ports" not in worker and compose["services"]["avalanchedb"]["environment"][
        "AVALANCHEDB_JOBS"
    ].endswith("inline}")
    for name in ("db", "backup"):  # the database images are pinned too
        assert "@sha256:" in compose["services"][name]["image"]


def test_secrets_and_backups_stay_out_of_the_image_and_the_runtime_reads_papers_without_the_extras() -> None:
    assert {".env", "backups"} <= set((ROOT / ".dockerignore").read_text(encoding="utf-8").split())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = " ".join(project["project"]["dependencies"])
    assert "pdfplumber" in runtime and "pyphot" not in runtime
    assert "filters" in set(project["project"]["optional-dependencies"])


def test_the_image_drops_unused_files_but_keeps_the_package_astropy_imports() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--no-install-package matplotlib" in dockerfile
    assert dockerfile.count("uv sync --frozen --no-dev") == dockerfile.count("$SKIP")
    assert "! -path '*/site-packages/astropy/tests'" in dockerfile
