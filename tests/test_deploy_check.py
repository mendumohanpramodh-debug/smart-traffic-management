from __future__ import annotations

import configparser
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import Database  # noqa: E402
from scripts import deploy_check  # noqa: E402


def _create_valid_deployment_root(tmp_path: Path, *, init_db: bool = True) -> tuple[Path, Path]:
    """Create a self-contained deployment directory with valid config, dirs, and optional DB."""
    for name in ("config", "logs", "output", "uploads", "data"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)

    source_cfg = ROOT / "config" / "system_config.json"
    cfg_path = tmp_path / "config" / "system_config.json"
    cfg_path.write_text(source_cfg.read_text(encoding="utf-8"), encoding="utf-8")

    if init_db:
        Database(tmp_path / "data" / "traffic.db")

    return tmp_path, cfg_path


def _strong_prod_env() -> dict[str, str]:
    return {
        "TRAFFIC_SECRET_KEY": secrets.token_hex(32),
        "TRAFFIC_ADMIN_PASSWORD": "Prod!Str0ng#Pass2026",
        "TRAFFIC_COOKIE_SECURE": "1",
    }


def _check_map(report: dict) -> dict[str, dict]:
    return {c["name"]: c for c in report["checks"]}


# ---------------------------------------------------------------------------
# Passing scenarios
# ---------------------------------------------------------------------------


def test_standard_mode_passes_with_security_warnings(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=True)
    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=False, env={})

    assert report["ok"] is True
    assert report["strict"] is False
    checks = _check_map(report)
    assert checks["python_version"]["status"] == "PASS"
    assert checks["config"]["status"] == "PASS"
    assert checks["runtime_dirs"]["status"] == "PASS"
    assert checks["security_env"]["status"] == "WARN"
    assert checks["database"]["status"] == "PASS"


def test_strict_mode_passes_with_strong_security_env(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=True)
    report = deploy_check.run_checks(
        root=root,
        config_path=cfg_path,
        strict=True,
        env=_strong_prod_env(),
    )

    assert report["ok"] is True
    assert report["strict"] is True
    assert report["summary"] == {"pass": 5, "warn": 0, "fail": 0}
    checks = _check_map(report)
    assert all(c["status"] == "PASS" for c in checks.values())


def test_fresh_deployment_without_existing_db_passes(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=False)
    report = deploy_check.run_checks(
        root=root,
        config_path=cfg_path,
        strict=True,
        env=_strong_prod_env(),
    )

    assert report["ok"] is True
    checks = _check_map(report)
    assert checks["database"]["status"] == "PASS"
    assert checks["database"]["details"]["exists"] is False


# ---------------------------------------------------------------------------
# --strict security environment failure scenarios
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_secret", "expected_fragment"),
    [
        ("", "TRAFFIC_SECRET_KEY is not set"),
        ("replace-with-64-hex-characters", "default/placeholder"),
        ("changeme", "default/placeholder"),
        ("short-key", "too short"),
    ],
)
def test_strict_fails_on_missing_or_weak_secret_key(
    tmp_path: Path, bad_secret: str, expected_fragment: str
):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    env = _strong_prod_env()
    env["TRAFFIC_SECRET_KEY"] = bad_secret

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=True, env=env)
    assert report["ok"] is False
    sec = _check_map(report)["security_env"]
    assert sec["status"] == "FAIL"
    assert expected_fragment in sec["message"]


@pytest.mark.parametrize(
    ("bad_password", "expected_fragment"),
    [
        ("", "TRAFFIC_ADMIN_PASSWORD is not set"),
        ("admin", "weak/default"),
        ("ChangeMe!123", "weak/default"),
        ("Short1!", "too short"),
        ("alllowercasepassword", "character variety"),
    ],
)
def test_strict_fails_on_missing_or_weak_admin_password(
    tmp_path: Path, bad_password: str, expected_fragment: str
):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    env = _strong_prod_env()
    env["TRAFFIC_ADMIN_PASSWORD"] = bad_password

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=True, env=env)
    assert report["ok"] is False
    sec = _check_map(report)["security_env"]
    assert sec["status"] == "FAIL"
    assert expected_fragment in sec["message"]


@pytest.mark.parametrize("cookie_value", ["", "0", "false", "no"])
def test_strict_fails_when_cookie_secure_is_off(tmp_path: Path, cookie_value: str):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    env = _strong_prod_env()
    env["TRAFFIC_COOKIE_SECURE"] = cookie_value

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=True, env=env)
    assert report["ok"] is False
    sec = _check_map(report)["security_env"]
    assert sec["status"] == "FAIL"
    assert "TRAFFIC_COOKIE_SECURE" in sec["message"]


# ---------------------------------------------------------------------------
# Structural / runtime failure scenarios
# ---------------------------------------------------------------------------


def test_python_version_below_3_10_fails(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    report = deploy_check.run_checks(
        root=root,
        config_path=cfg_path,
        strict=False,
        env=_strong_prod_env(),
        version_info=(3, 9, 18),
    )
    assert report["ok"] is False
    assert _check_map(report)["python_version"]["status"] == "FAIL"


def test_missing_config_fails(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    cfg_path.unlink()

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=False, env=_strong_prod_env())
    assert report["ok"] is False
    assert _check_map(report)["config"]["status"] == "FAIL"


def test_invalid_config_schema_fails(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    cfg_path.write_text(json.dumps({"signal": {"min_green": 90, "max_green": 10}}), encoding="utf-8")

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=False, env=_strong_prod_env())
    assert report["ok"] is False
    cfg = _check_map(report)["config"]
    assert cfg["status"] == "FAIL"
    assert "min_green" in cfg["message"]


def test_missing_runtime_directory_fails(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path)
    (root / "uploads").rmdir()

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=False, env=_strong_prod_env())
    assert report["ok"] is False
    dirs = _check_map(report)["runtime_dirs"]
    assert dirs["status"] == "FAIL"
    assert "uploads" in dirs["message"]


def test_corrupted_sqlite_database_fails(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=False)
    db_file = root / "data" / "traffic.db"
    db_file.write_bytes(b"this is not a valid sqlite database file at all")

    report = deploy_check.run_checks(root=root, config_path=cfg_path, strict=False, env=_strong_prod_env())
    assert report["ok"] is False
    db_check = _check_map(report)["database"]
    assert db_check["status"] == "FAIL"


# ---------------------------------------------------------------------------
# CLI execution and --json output
# ---------------------------------------------------------------------------


def test_cli_json_output_passing_strict(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=True)
    env = {**os.environ, **_strong_prod_env()}
    # Ensure secrets are never echoed in output
    secret_val = env["TRAFFIC_SECRET_KEY"]
    password_val = env["TRAFFIC_ADMIN_PASSWORD"]

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "deploy_check.py"),
            "--root",
            str(root),
            "--config",
            str(cfg_path),
            "--strict",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert secret_val not in proc.stdout
    assert password_val not in proc.stdout

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["strict"] is True
    assert payload["summary"] == {"pass": 5, "warn": 0, "fail": 0}
    assert {c["name"] for c in payload["checks"]} == {
        "python_version",
        "config",
        "runtime_dirs",
        "security_env",
        "database",
    }


def test_cli_json_output_failing_strict(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"TRAFFIC_SECRET_KEY", "TRAFFIC_ADMIN_PASSWORD", "TRAFFIC_COOKIE_SECURE", "TRAFFIC_CONFIG"}
    }

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "deploy_check.py"),
            "--root",
            str(root),
            "--config",
            str(cfg_path),
            "--strict",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["strict"] is True
    assert payload["summary"]["fail"] >= 1
    sec = _check_map(payload)["security_env"]
    assert sec["status"] == "FAIL"
    assert len(sec["details"]["issues"]) == 3


def test_cli_table_output_format(tmp_path: Path):
    root, cfg_path = _create_valid_deployment_root(tmp_path, init_db=True)
    env = {**os.environ, **_strong_prod_env()}

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "deploy_check.py"),
            "--root",
            str(root),
            "--config",
            str(cfg_path),
            "--strict",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "CHECK" in proc.stdout
    assert "STATUS" in proc.stdout
    assert "Overall: PASS (strict mode)" in proc.stdout


# ---------------------------------------------------------------------------
# Systemd service unit validation
# ---------------------------------------------------------------------------


def test_systemd_service_unit_hardening():
    unit_path = ROOT / "deploy" / "systemd" / "smart-traffic.service"
    assert unit_path.is_file(), f"Missing systemd unit: {unit_path}"

    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # preserve case of systemd directives
    parser.read(unit_path, encoding="utf-8")

    assert {"Unit", "Service", "Install"}.issubset(parser.sections())
    service = parser["Service"]

    assert service["User"] == "smarttraffic"
    assert service["Group"] == "smarttraffic"
    assert service["EnvironmentFile"] == "-/etc/smart-traffic/env"
    assert "-c gunicorn.conf.py wsgi:app" in service["ExecStart"]
    assert service["Restart"] == "on-failure"
    assert service["RestartSec"] == "5"
    assert service["TimeoutStopSec"] == "30"
    assert service["NoNewPrivileges"] == "true"
    assert service["ProtectSystem"] == "strict"
    assert service["ProtectHome"] == "true"
    assert service["PrivateTmp"] == "true"

    rw_paths = service["ReadWritePaths"].split()
    for runtime_dir in ("data", "logs", "uploads", "output"):
        assert any(p.endswith(f"/{runtime_dir}") for p in rw_paths), f"ReadWritePaths missing {runtime_dir}"
