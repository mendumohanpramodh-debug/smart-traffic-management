from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

COMPOSE_FILE = Path(__file__).resolve().parent.parent / "docker-compose.yml"


def _load_compose() -> dict:
    data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_compose_v2_structure():
    data = _load_compose()
    assert "version" not in data, "Compose v2 files should not declare a deprecated top-level version key"
    assert "services" in data and "traffic" in data["services"]


def test_traffic_service_hardening():
    service = _load_compose()["services"]["traffic"]

    assert service["restart"] == "unless-stopped"

    security_opt = service["security_opt"]
    assert "no-new-privileges:true" in security_opt

    logging_cfg = service["logging"]
    assert logging_cfg["driver"] == "json-file"
    assert logging_cfg["options"]["max-size"] == "10m"
    assert logging_cfg["options"]["max-file"] == "5"

    healthcheck = service["healthcheck"]
    test_cmd = healthcheck["test"]
    joined_cmd = " ".join(test_cmd) if isinstance(test_cmd, list) else str(test_cmd)
    assert "/healthz" in joined_cmd
    assert healthcheck["interval"]
    assert healthcheck["timeout"]
    assert healthcheck["retries"] >= 1
    assert healthcheck["start_period"]


def test_traffic_service_env_file_and_preserved_config():
    data = _load_compose()
    service = data["services"]["traffic"]

    env_files = service["env_file"]
    assert any(
        isinstance(entry, dict) and entry.get("path") == ".env" and entry.get("required") is False
        for entry in env_files
    )

    assert "127.0.0.1:5000:5000" in service["ports"]
    assert service["environment"]["TRAFFIC_DB_PATH"] == "/app/data/traffic.db"
    assert service["environment"]["TRAFFIC_LOG_LEVEL"] == "INFO"

    expected_mounts = {
        "traffic-data:/app/data",
        "traffic-logs:/app/logs",
        "traffic-uploads:/app/uploads",
        "traffic-output:/app/output",
    }
    assert expected_mounts.issubset(set(service["volumes"]))
    assert {"traffic-data", "traffic-logs", "traffic-uploads", "traffic-output"}.issubset(
        set(data["volumes"])
    )
