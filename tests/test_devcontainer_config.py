"""Validation tests for the VS Code Dev Container configuration."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEVCONTAINER_PATH = REPO_ROOT / ".devcontainer" / "devcontainer.json"

REQUIRED_EXTENSIONS = {
    "ms-python.python",
    "charliermarsh.ruff",
    "tamasfe.even-better-toml",
    "redhat.vscode-yaml",
}

SENSITIVE_ENV_KEY_PATTERN = re.compile(
    r"(SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL)",
    re.IGNORECASE,
)

SECRET_VALUE_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
)


@pytest.fixture(scope="module")
def devcontainer_raw() -> str:
    assert DEVCONTAINER_PATH.is_file(), f"Missing {DEVCONTAINER_PATH}"
    return DEVCONTAINER_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def devcontainer(devcontainer_raw: str) -> dict[str, Any]:
    parsed = json.loads(devcontainer_raw)
    assert isinstance(parsed, dict)
    return parsed


def test_devcontainer_parses_as_strict_json(devcontainer_raw: str) -> None:
    """devcontainer.json must be strict standard JSON with no comments or trailing commas."""
    parsed = json.loads(devcontainer_raw)
    assert isinstance(parsed, dict)
    assert "//" not in devcontainer_raw or "://" in devcontainer_raw


def test_required_top_level_fields(devcontainer: dict[str, Any]) -> None:
    """Required Dev Container fields must be present with expected types."""
    assert isinstance(devcontainer.get("name"), str) and devcontainer["name"].strip()
    assert devcontainer.get("image") == "mcr.microsoft.com/devcontainers/python:3.11-bookworm"
    assert isinstance(devcontainer.get("forwardPorts"), list)
    assert isinstance(devcontainer.get("portsAttributes"), dict)
    assert isinstance(devcontainer.get("postCreateCommand"), (str, list, dict))
    assert isinstance(devcontainer.get("customizations"), dict)
    assert isinstance(devcontainer.get("remoteEnv"), dict)


def test_dashboard_port_forwarding_and_label(devcontainer: dict[str, Any]) -> None:
    """Port 5000 must be forwarded and labeled for the Smart Traffic Dashboard."""
    assert 5000 in devcontainer["forwardPorts"]
    port_attrs = devcontainer["portsAttributes"].get("5000")
    assert isinstance(port_attrs, dict)
    assert port_attrs.get("label") == "Smart Traffic Dashboard"


def test_post_create_command_is_cpu_friendly(devcontainer: dict[str, Any]) -> None:
    """postCreateCommand must install CPU requirements without GPU/CUDA packages."""
    cmd = devcontainer["postCreateCommand"]
    cmd_text = " ".join(cmd) if isinstance(cmd, list) else json.dumps(cmd) if isinstance(cmd, dict) else cmd
    lowered = cmd_text.lower()

    assert "requirements-cpu.txt" in cmd_text
    assert "requirements.txt" in cmd_text
    assert "--no-cache-dir" in cmd_text
    assert "pip install" in lowered

    for gpu_token in ("requirements-gpu.txt", "cuda", "nvidia", "cu11", "cu12"):
        assert gpu_token not in lowered, f"Unexpected GPU/CUDA reference: {gpu_token}"


def test_vscode_extensions(devcontainer: dict[str, Any]) -> None:
    """Required VS Code Python, Ruff, TOML, and YAML extensions must be configured."""
    vscode = devcontainer["customizations"].get("vscode")
    assert isinstance(vscode, dict)
    extensions = vscode.get("extensions")
    assert isinstance(extensions, list)
    assert REQUIRED_EXTENSIONS.issubset(set(extensions))


def test_vscode_settings(devcontainer: dict[str, Any]) -> None:
    """VS Code settings must configure Python interpreter, pytest on tests/, and Ruff."""
    settings = devcontainer["customizations"]["vscode"].get("settings")
    assert isinstance(settings, dict)

    interpreter = settings.get("python.defaultInterpreterPath")
    assert isinstance(interpreter, str) and "python" in interpreter

    assert settings.get("python.testing.pytestEnabled") is True
    pytest_args = settings.get("python.testing.pytestArgs")
    assert isinstance(pytest_args, list) and "tests" in pytest_args

    python_editor = settings.get("[python]")
    assert isinstance(python_editor, dict)
    assert python_editor.get("editor.defaultFormatter") == "charliermarsh.ruff"


def test_remote_env_safe_defaults(devcontainer: dict[str, Any]) -> None:
    """remoteEnv must provide safe development defaults."""
    remote_env = devcontainer["remoteEnv"]
    assert remote_env.get("TRAFFIC_ENV") == "development"
    assert remote_env.get("PYTHONUNBUFFERED") == "1"


def test_no_hardcoded_secrets(devcontainer: dict[str, Any], devcontainer_raw: str) -> None:
    """Configuration must contain zero hardcoded secrets or sensitive env vars."""
    for env_section in ("remoteEnv", "containerEnv"):
        env_map = devcontainer.get(env_section, {})
        if not isinstance(env_map, dict):
            continue
        for key, value in env_map.items():
            assert not SENSITIVE_ENV_KEY_PATTERN.search(str(key)), (
                f"Sensitive env key {key!r} must not be defined in {env_section}"
            )
            assert isinstance(value, str)

    for pattern in SECRET_VALUE_PATTERNS:
        assert not pattern.search(devcontainer_raw), (
            f"Potential secret matched pattern {pattern.pattern!r}"
        )

    for forbidden_key in ("TRAFFIC_SECRET_KEY", "TRAFFIC_API_KEY", "TRAFFIC_ADMIN_PASSWORD"):
        assert forbidden_key not in devcontainer_raw
