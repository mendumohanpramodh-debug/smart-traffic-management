"""Validation tests for VS Code workspace configuration files.

Pure-Python test suite (no cv2, PyYAML, or YOLO weights required) verifying
strict JSON syntax, required schema fields, unique task/launch labels, and
absence of hardcoded secrets or absolute user paths.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VSCODE_DIR = REPO_ROOT / ".vscode"

CONFIG_FILES = (
    "extensions.json",
    "tasks.json",
    "launch.json",
)

REQUIRED_EXTENSIONS = {
    "ms-python.python",
    "charliermarsh.ruff",
    "ms-azuretools.vscode-docker",
    "redhat.vscode-yaml",
}

EXPECTED_TASKS = {
    "Run Dashboard": "python main.py",
    "Run Pytest Suite": "pytest -q",
    "Run Ruff Lint": "ruff check .",
    "Byte-compile Check": (
        "python -m compileall -q core detection signal_control "
        "dashboard scripts main.py wsgi.py"
    ),
}

SECRET_KEY_PATTERN = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|access[_-]?token|private[_-]?key|auth[_-]?token)",
    re.IGNORECASE,
)

SECRET_VALUE_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----"),
)

ABSOLUTE_USER_PATH_PATTERNS = (
    re.compile(r"/Users/[^/\s\"']+"),
    re.compile(r"/home/[^/\s\"']+"),
    re.compile(r"/root/"),
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+"),
    re.compile(r"[A-Za-z]:/Users/[^/\s\"']+"),
)


def _load_json(filename: str) -> dict[str, Any]:
    path = VSCODE_DIR / filename
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert isinstance(data, dict), f"{filename} top-level JSON must be an object"
    return data


def _iter_key_values(obj: Any) -> list[tuple[str, Any]]:
    pairs: list[tuple[str, Any]] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            pairs.append((str(key), value))
            pairs.extend(_iter_key_values(value))
    elif isinstance(obj, list):
        for item in obj:
            pairs.extend(_iter_key_values(item))
    return pairs


@pytest.mark.parametrize("filename", CONFIG_FILES)
def test_vscode_config_exists_and_is_strict_json(filename: str) -> None:
    path = VSCODE_DIR / filename
    assert path.is_file(), f"Missing VS Code config file: {path}"
    data = _load_json(filename)
    assert isinstance(data, dict)


def test_extensions_json_schema_and_recommendations() -> None:
    data = _load_json("extensions.json")
    assert "recommendations" in data
    recommendations = data["recommendations"]
    assert isinstance(recommendations, list)
    assert all(isinstance(ext, str) and ext.strip() for ext in recommendations)
    assert len(recommendations) == len(set(recommendations)), (
        "Duplicate entries found in .vscode/extensions.json recommendations"
    )
    assert REQUIRED_EXTENSIONS.issubset(set(recommendations))


def test_tasks_json_schema_unique_labels_and_commands() -> None:
    data = _load_json("tasks.json")
    assert data.get("version") == "2.0.0"
    tasks = data.get("tasks")
    assert isinstance(tasks, list) and len(tasks) >= len(EXPECTED_TASKS)

    labels: list[str] = []
    label_to_command: dict[str, str] = {}
    for task in tasks:
        assert isinstance(task, dict)
        label = task.get("label")
        task_type = task.get("type")
        command = task.get("command")
        assert isinstance(label, str) and label.strip()
        assert isinstance(task_type, str) and task_type.strip()
        assert isinstance(command, str) and command.strip()
        labels.append(label)
        label_to_command[label] = command

    assert len(labels) == len(set(labels)), (
        "Duplicate task labels found in .vscode/tasks.json"
    )

    for expected_label, expected_cmd in EXPECTED_TASKS.items():
        assert expected_label in label_to_command, (
            f"Missing required task: {expected_label}"
        )
        assert label_to_command[expected_label] == expected_cmd


def test_launch_json_schema_unique_names_and_targets() -> None:
    data = _load_json("launch.json")
    assert data.get("version") == "0.2.0"
    configurations = data.get("configurations")
    assert isinstance(configurations, list) and len(configurations) >= 2

    names: list[str] = []
    by_name: dict[str, dict[str, Any]] = {}
    for cfg in configurations:
        assert isinstance(cfg, dict)
        name = cfg.get("name")
        cfg_type = cfg.get("type")
        request = cfg.get("request")
        assert isinstance(name, str) and name.strip()
        assert isinstance(cfg_type, str) and cfg_type.strip()
        assert isinstance(request, str) and request.strip()
        names.append(name)
        by_name[name] = cfg

    assert len(names) == len(set(names)), (
        "Duplicate launch configuration names found in .vscode/launch.json"
    )

    assert "Debug Smart Traffic Main" in by_name
    main_cfg = by_name["Debug Smart Traffic Main"]
    assert main_cfg.get("request") == "launch"
    assert "main.py" in str(main_cfg.get("program", ""))

    assert "Debug Pytest Current File" in by_name
    pytest_cfg = by_name["Debug Pytest Current File"]
    assert pytest_cfg.get("request") == "launch"
    assert pytest_cfg.get("module") == "pytest"


@pytest.mark.parametrize("filename", CONFIG_FILES)
def test_vscode_configs_have_no_hardcoded_secrets(filename: str) -> None:
    path = VSCODE_DIR / filename
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)

    for pattern in SECRET_VALUE_PATTERNS:
        assert not pattern.search(raw), (
            f"Potential hardcoded secret matched {pattern.pattern!r} in {filename}"
        )

    for key, value in _iter_key_values(data):
        if SECRET_KEY_PATTERN.search(key) and isinstance(value, str) and value.strip():
            pytest.fail(
                f"Suspicious secret key {key!r} has non-empty value in {filename}"
            )


@pytest.mark.parametrize("filename", CONFIG_FILES)
def test_vscode_configs_have_no_absolute_user_paths(filename: str) -> None:
    path = VSCODE_DIR / filename
    raw = path.read_text(encoding="utf-8")

    for pattern in ABSOLUTE_USER_PATH_PATTERNS:
        assert not pattern.search(raw), (
            f"Absolute user path matched {pattern.pattern!r} in {filename}"
        )
