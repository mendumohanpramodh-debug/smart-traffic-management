from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import edge_preflight  # noqa: E402


def _checks_by_name(report: edge_preflight.PreflightReport) -> dict[str, edge_preflight.PreflightCheck]:
    return {check.name: check for check in report.checks}


def test_passing_preflight_and_non_mutating_data_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"camera_source": "data/demo.mp4"}), encoding="utf-8")

    # Non-existent nested data directory should pass via writable parent without being created.
    nested_data_dir = tmp_path / "nested" / "edge_data"
    assert not nested_data_dir.exists()

    report = edge_preflight.run_preflight(
        data_dir=nested_data_dir,
        config=config_file,
        min_disk_mb=1,
        strict=True,
    )
    checks = _checks_by_name(report)

    assert report.ready is True
    assert set(checks) == {
        "python_version",
        "disk_space",
        "data_dir_writable",
        "cpu_cores",
        "config_readable",
    }
    assert all(check.status == "pass" for check in report.checks)
    assert not nested_data_dir.exists()
    assert not (tmp_path / "nested").exists()

    formatted = edge_preflight.format_report(report)
    assert "READY" in formatted
    assert "python_version" in formatted
    assert "disk_space" in formatted


def test_disk_space_threshold_failure_via_cli(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)

    exit_code = edge_preflight.main(
        [
            "--data-dir",
            str(tmp_path),
            "--min-disk-mb",
            "999999999",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    checks = {item["name"]: item for item in payload["checks"]}

    assert exit_code == 1
    assert payload["ready"] is False
    assert checks["disk_space"]["status"] == "fail"


def test_missing_config_file_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    missing = tmp_path / "does_not_exist.json"

    exit_code = edge_preflight.main(
        [
            "--data-dir",
            str(tmp_path),
            "--config",
            str(missing),
            "--min-disk-mb",
            "1",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    checks = {item["name"]: item for item in payload["checks"]}

    assert exit_code == 1
    assert payload["ready"] is False
    assert checks["config_readable"]["status"] == "fail"


def test_invalid_json_config_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    bad_config = tmp_path / "broken.json"
    bad_config.write_text("{not valid json", encoding="utf-8")

    exit_code = edge_preflight.main(
        [
            "--data-dir",
            str(tmp_path),
            "--config",
            str(bad_config),
            "--min-disk-mb",
            "1",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    checks = {item["name"]: item for item in payload["checks"]}

    assert exit_code == 1
    assert payload["ready"] is False
    assert checks["config_readable"]["status"] == "fail"


def test_strict_mode_escalates_warnings(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 1)

    non_strict_exit = edge_preflight.main(
        ["--data-dir", str(tmp_path), "--min-disk-mb", "1", "--json"]
    )
    non_strict_payload = json.loads(capsys.readouterr().out)
    non_strict_checks = {item["name"]: item for item in non_strict_payload["checks"]}

    assert non_strict_exit == 0
    assert non_strict_payload["ready"] is True
    assert non_strict_payload["strict"] is False
    assert non_strict_checks["cpu_cores"]["status"] == "warn"

    strict_exit = edge_preflight.main(
        ["--data-dir", str(tmp_path), "--min-disk-mb", "1", "--strict", "--json"]
    )
    strict_payload = json.loads(capsys.readouterr().out)
    strict_checks = {item["name"]: item for item in strict_payload["checks"]}

    assert strict_exit == 1
    assert strict_payload["ready"] is False
    assert strict_payload["strict"] is True
    assert strict_checks["cpu_cores"]["status"] == "warn"


def test_json_output_schema(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 4)

    exit_code = edge_preflight.main(
        ["--data-dir", str(tmp_path), "--min-disk-mb", "1", "--json"]
    )
    assert exit_code == 0

    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload["ready"], bool)
    assert isinstance(payload["strict"], bool)
    assert isinstance(payload["platform"], dict)
    for key in ("system", "release", "machine", "python_version"):
        assert key in payload["platform"]
        assert isinstance(payload["platform"][key], str)

    assert isinstance(payload["checks"], list)
    assert len(payload["checks"]) == 5
    for check in payload["checks"]:
        assert set(check.keys()) == {"name", "status", "detail"}
        assert isinstance(check["name"], str)
        assert check["status"] in {"pass", "warn", "fail"}
        assert isinstance(check["detail"], str)
        assert check["detail"]


def test_python_version_and_data_dir_file_failures(tmp_path: Path) -> None:
    old_py = edge_preflight.check_python_version((3, 9, 18))
    assert old_py.name == "python_version"
    assert old_py.status == "fail"

    file_not_dir = tmp_path / "not_a_dir"
    file_not_dir.write_text("x", encoding="utf-8")
    dir_check = edge_preflight.check_data_dir_writable(file_not_dir)
    assert dir_check.name == "data_dir_writable"
    assert dir_check.status == "fail"


def test_cli_help_exits_zero() -> None:
    script = ROOT / "scripts" / "edge_preflight.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    for flag in ("--data-dir", "--config", "--min-disk-mb", "--strict", "--json"):
        assert flag in result.stdout
