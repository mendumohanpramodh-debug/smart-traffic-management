"""Self-contained unit and CLI tests for scripts/onboard.py.

Uses only the Python standard library and pytest (zero cv2, PyYAML, or YOLO weights).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import onboard  # noqa: E402

SCRIPT_PATH = ROOT / "scripts" / "onboard.py"


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        values[key] = val
    return values


def test_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    for flag in (
        "--non-interactive",
        "--dry-run",
        "--env-file",
        "--data-dir",
        "--mode",
        "--force",
        "--json",
    ):
        assert flag in proc.stdout


def test_dry_run_writes_no_files_and_redacts_secrets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / "nested" / ".env"
    data_dir = tmp_path / "custom_data"

    rc = onboard.main(
        [
            "--non-interactive",
            "--dry-run",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(data_dir),
            "--mode",
            "cpu",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert not env_file.exists()
    assert not env_file.parent.exists()
    assert not data_dir.exists()
    assert onboard.REDACTED in captured.out
    for key in onboard.SECRET_KEYS:
        assert f"{key}={onboard.REDACTED}" in captured.out


def test_non_interactive_creates_env_with_unique_random_secrets_and_permissions(
    tmp_path: Path,
) -> None:
    env_a = tmp_path / "run_a" / ".env"
    data_a = tmp_path / "run_a" / "data"
    env_b = tmp_path / "run_b" / ".env"
    data_b = tmp_path / "run_b" / "data"

    rc_a = onboard.main(
        [
            "--non-interactive",
            "--env-file",
            str(env_a),
            "--data-dir",
            str(data_a),
            "--mode",
            "cpu",
        ]
    )
    rc_b = onboard.main(
        [
            "--non-interactive",
            "--env-file",
            str(env_b),
            "--data-dir",
            str(data_b),
            "--mode",
            "demo",
        ]
    )

    assert rc_a == 0
    assert rc_b == 0
    assert env_a.exists()
    assert env_b.exists()
    assert data_a.is_dir()
    assert data_b.is_dir()

    parsed_a = _parse_env_file(env_a)
    parsed_b = _parse_env_file(env_b)

    for key in onboard.SECRET_KEYS:
        assert len(parsed_a[key]) >= 32
        assert len(parsed_b[key]) >= 32
        assert parsed_a[key] != parsed_b[key]
        assert "replace-with" not in parsed_a[key]
        assert parsed_a[key] != onboard.REDACTED

    assert parsed_a["TRAFFIC_DEVICE"] == "cpu"
    assert parsed_b["TRAFFIC_DEVICE"] == "auto"

    if os.name == "posix":
        assert (env_a.stat().st_mode & 0o777) == 0o600
        assert (env_b.stat().st_mode & 0o777) == 0o600


def test_refuses_overwrite_without_force(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / ".env"
    original = "TRAFFIC_SECRET_KEY=existing-secret-do-not-touch\n"
    env_file.write_text(original, encoding="utf-8")

    rc = onboard.main(
        [
            "--non-interactive",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(tmp_path / "data"),
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert rc != 0
    assert env_file.read_text(encoding="utf-8") == original
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["status"] == "exists"
    assert payload["wrote_env"] is False


def test_force_overwrites_existing_env(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TRAFFIC_SECRET_KEY=old-value\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(env_file, 0o644)

    rc = onboard.main(
        [
            "--non-interactive",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(tmp_path / "data"),
            "--mode",
            "rtsp",
            "--force",
        ]
    )

    assert rc == 0
    parsed = _parse_env_file(env_file)
    assert parsed["TRAFFIC_SECRET_KEY"] != "old-value"
    assert len(parsed["TRAFFIC_SECRET_KEY"]) >= 32
    assert parsed["TRAFFIC_CAMERA_SOURCE"].startswith("rtsp://")
    if os.name == "posix":
        assert (env_file.stat().st_mode & 0o777) == 0o600


def test_json_output_redacts_secrets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / ".env"
    data_dir = tmp_path / "data"

    rc = onboard.main(
        [
            "--non-interactive",
            "--env-file",
            str(env_file),
            "--data-dir",
            str(data_dir),
            "--mode",
            "cpu",
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["wrote_env"] is True
    assert payload["secrets_redacted"] is True
    assert set(payload["secrets_generated"]) == set(onboard.SECRET_KEYS)

    written = _parse_env_file(env_file)
    for key in onboard.SECRET_KEYS:
        secret_value = written[key]
        assert secret_value not in captured.out
        assert f"{key}={onboard.REDACTED}" in payload["preview"]


def test_build_env_content_modes_and_validation() -> None:
    cpu_env = onboard.build_env_content(mode="cpu")
    demo_env = onboard.build_env_content(mode="demo")
    rtsp_env = onboard.build_env_content(mode="rtsp")

    assert "TRAFFIC_DEVICE=cpu" in cpu_env
    assert "TRAFFIC_MODEL=models/yolo11n.pt" in cpu_env
    assert "TRAFFIC_MODEL=models/yolo11m.pt" in demo_env
    assert "TRAFFIC_CAMERA_SOURCE=rtsp://" in rtsp_env

    with pytest.raises(ValueError, match="Unsupported mode"):
        onboard.build_env_content(mode="invalid")


def test_check_environment_returns_expected_structure(tmp_path: Path) -> None:
    env_info = onboard.check_environment(
        env_file=tmp_path / ".env",
        data_dir=tmp_path / "data",
    )
    assert env_info["python"]["ok"] is True
    assert env_info["sqlite"]["ok"] is True
    assert env_info["data_dir"]["writable"] is True
    assert env_info["env_file"]["exists"] is False
    assert isinstance(env_info["packages"]["required"], dict)
    assert isinstance(env_info["packages"]["optional"], dict)


def test_interactive_onboarding_with_mocked_input(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    data_dir = tmp_path / "rtsp_data"
    answers = iter(["rtsp", str(data_dir), "rtsp://10.0.0.5:554/cam1"])

    result = onboard.run_onboarding(
        env_file=env_file,
        data_dir=tmp_path / "ignored",
        mode="cpu",
        non_interactive=False,
        dry_run=False,
        force=False,
        input_fn=lambda _prompt: next(answers),
    )

    assert result["ok"] is True
    assert result["mode"] == "rtsp"
    parsed = _parse_env_file(env_file)
    assert parsed["TRAFFIC_CAMERA_SOURCE"] == "rtsp://10.0.0.5:554/cam1"
    assert parsed["TRAFFIC_DB_PATH"].endswith("rtsp_data/traffic.db")
