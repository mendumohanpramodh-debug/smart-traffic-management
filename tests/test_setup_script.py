"""Unit tests for the turnkey bootstrap script (scripts/setup.py)."""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "setup.py"


def _load_setup_module():
    spec = importlib.util.spec_from_file_location("traffic_setup_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup_script = _load_setup_module()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Isolated project root with real .env.example and config/system_config.json."""
    shutil.copy2(ROOT / ".env.example", tmp_path / ".env.example")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    shutil.copy2(ROOT / "config" / "system_config.json", cfg_dir / "system_config.json")
    return tmp_path


def test_script_is_executable_and_stdlib_only():
    if os.name == "posix":
        mode = stat.S_IMODE(SCRIPT_PATH.stat().st_mode)
        assert mode == 0o755, f"expected 0755 on scripts/setup.py, got {oct(mode)}"

    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    stdlib_names = sys.stdlib_module_names
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    non_stdlib = imported - stdlib_names
    assert not non_stdlib, f"scripts/setup.py must be stdlib-only, found: {non_stdlib}"


def test_fresh_setup_creates_dirs_and_env_with_0600_permissions(workspace: Path, capsys):
    rc = setup_script.main(["--root", str(workspace)])
    assert rc == 0

    for rel in setup_script.RUNTIME_DIRS:
        target = workspace / rel
        assert target.is_dir(), f"missing runtime directory {rel}"
        if os.name == "posix":
            dir_mode = stat.S_IMODE(target.stat().st_mode)
            assert dir_mode & 0o002 == 0, f"runtime dir {rel} must not be world-writable"

    env_path = workspace / ".env"
    assert env_path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

    values = setup_script.parse_env_file(env_path)
    assert re.fullmatch(r"[0-9a-f]{64}", values["TRAFFIC_SECRET_KEY"])
    assert values["TRAFFIC_SECRET_KEY"] != "replace-with-64-hex-characters"
    assert len(values["TRAFFIC_ADMIN_PASSWORD"]) >= 20
    assert values["TRAFFIC_COOKIE_SECURE"] == "0"
    assert values["TRAFFIC_TRUST_PROXY"] == "0"
    assert "TRAFFIC_DISABLE_WORKER" not in values

    # Admin password is shown once in non-quiet output.
    captured = capsys.readouterr()
    assert values["TRAFFIC_ADMIN_PASSWORD"] in captured.out


def test_no_overwrite_without_force_and_overwrite_with_force(workspace: Path):
    env_path = workspace / ".env"
    sentinel = "TRAFFIC_SECRET_KEY=keep-existing-content\n"
    env_path.write_text(sentinel, encoding="utf-8")

    rc = setup_script.main(["--root", str(workspace), "--quiet"])
    assert rc == 0
    assert env_path.read_text(encoding="utf-8") == sentinel

    rc_force = setup_script.main(["--root", str(workspace), "--force", "--quiet"])
    assert rc_force == 0
    new_content = env_path.read_text(encoding="utf-8")
    assert new_content != sentinel
    values = setup_script.parse_env_file(env_path)
    assert re.fullmatch(r"[0-9a-f]{64}", values["TRAFFIC_SECRET_KEY"])
    if os.name == "posix":
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("dev", {"TRAFFIC_COOKIE_SECURE": "0", "TRAFFIC_TRUST_PROXY": "0"}),
        ("prod", {"TRAFFIC_COOKIE_SECURE": "1", "TRAFFIC_TRUST_PROXY": "1"}),
        (
            "demo",
            {
                "TRAFFIC_COOKIE_SECURE": "0",
                "TRAFFIC_TRUST_PROXY": "0",
                "TRAFFIC_DISABLE_WORKER": "1",
            },
        ),
    ],
)
def test_mode_presets(workspace: Path, mode: str, expected: dict[str, str]):
    rc = setup_script.main(["--root", str(workspace), "--mode", mode, "--quiet"])
    assert rc == 0

    values = setup_script.parse_env_file(workspace / ".env")
    for key, val in expected.items():
        assert values.get(key) == val

    if mode != "demo":
        assert values.get("TRAFFIC_DISABLE_WORKER") != "1"


def test_dry_run_makes_no_filesystem_changes(workspace: Path, capsys):
    rc = setup_script.main(["--root", str(workspace), "--mode", "prod", "--dry-run"])
    assert rc == 0

    assert not (workspace / ".env").exists()
    for rel in setup_script.RUNTIME_DIRS:
        assert not (workspace / rel).exists()

    out = capsys.readouterr().out
    assert "[DRY-RUN]" in out


def test_quiet_never_logs_secrets(workspace: Path, capsys):
    rc = setup_script.main(["--root", str(workspace), "--quiet"])
    assert rc == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    values = setup_script.parse_env_file(workspace / ".env")
    assert values["TRAFFIC_ADMIN_PASSWORD"] not in captured.out
    assert values["TRAFFIC_SECRET_KEY"] not in captured.out


def test_custom_env_file_path(workspace: Path):
    custom_env = workspace / "deploy" / "prod.env"
    rc = setup_script.main(
        ["--root", str(workspace), "--mode", "prod", "--env-file", str(custom_env), "--quiet"]
    )
    assert rc == 0
    assert custom_env.is_file()
    assert not (workspace / ".env").exists()
    if os.name == "posix":
        assert stat.S_IMODE(custom_env.stat().st_mode) == 0o600


def test_config_json_validation_rejects_corrupt_json(workspace: Path):
    (workspace / "config" / "system_config.json").write_text("{not valid json", encoding="utf-8")

    rc = setup_script.main(["--root", str(workspace), "--quiet"])
    assert rc != 0
    assert not (workspace / ".env").exists()


def test_check_mode_passes_after_setup_and_detects_issues(workspace: Path):
    # Fails before setup.
    assert setup_script.main(["--root", str(workspace), "--check", "--quiet"]) == 1

    # Passes after setup.
    assert setup_script.main(["--root", str(workspace), "--mode", "prod", "--quiet"]) == 0
    assert setup_script.main(["--root", str(workspace), "--mode", "prod", "--check", "--quiet"]) == 0

    # Fails if mode doesn't match prod flags.
    assert setup_script.main(["--root", str(workspace), "--mode", "demo", "--check", "--quiet"]) == 1

    # Fails if .env has loose permissions on POSIX.
    if os.name == "posix":
        os.chmod(workspace / ".env", 0o644)
        assert setup_script.main(["--root", str(workspace), "--check", "--quiet"]) == 1
        os.chmod(workspace / ".env", 0o600)
        assert setup_script.main(["--root", str(workspace), "--check", "--quiet"]) == 0


def test_secret_entropy_and_uniqueness():
    keys = [setup_script.generate_secret_key() for _ in range(32)]
    assert len(set(keys)) == 32
    for key in keys:
        assert len(key) == 64
        assert re.fullmatch(r"[0-9a-f]{64}", key)
        # 64 hex chars drawn uniformly from 16 nibbles should have high symbol diversity.
        assert len(set(key)) >= 10

    passwords = [setup_script.generate_admin_password() for _ in range(32)]
    assert len(set(passwords)) == 32
    for pwd in passwords:
        assert len(pwd) == setup_script.ADMIN_PASSWORD_LENGTH
        assert any(c.isupper() for c in pwd)
        assert any(c.islower() for c in pwd)
        assert any(c.isdigit() for c in pwd)
        assert any(c in setup_script.PASSWORD_SYMBOLS for c in pwd)
        assert len(set(pwd)) >= 12


def test_cli_invocation_as_subprocess(workspace: Path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--root", str(workspace), "--mode", "demo", "--quiet"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    values = setup_script.parse_env_file(workspace / ".env")
    assert values["TRAFFIC_DISABLE_WORKER"] == "1"

    check_result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--root", str(workspace), "--mode", "demo", "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_result.returncode == 0, check_result.stderr
    assert "[OK]" in check_result.stdout
