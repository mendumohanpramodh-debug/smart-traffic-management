"""Self-contained pytest suite for scripts/release_verify.py."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "release_verify.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.release_verify import (  # noqa: E402
    CheckOutcome,
    ReleaseReport,
    main,
    verify_release,
)


def _create_valid_repo(root: Path) -> Path:
    """Populate a minimal synthetic repository that passes all release gates."""
    (root / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (root / "main.py").write_text("def run() -> int:\n    return 0\n", encoding="utf-8")
    (root / "requirements-cpu.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    (root / ".env.example").write_text("TRAFFIC_SECRET_KEY=changeme\n", encoding="utf-8")

    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "system_config.json").write_text(
        json.dumps({"app": "smart-traffic", "lanes": 4}),
        encoding="utf-8",
    )

    (root / "core").mkdir(parents=True, exist_ok=True)
    (root / "core" / "sample.py").write_text("VALUE = 42\n", encoding="utf-8")

    (root / "dashboard" / "templates").mkdir(parents=True, exist_ok=True)
    (root / "dashboard" / "templates" / "base.html").write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="/static/app.css"></head></html>\n',
        encoding="utf-8",
    )
    return root


def _check_by_name(report: ReleaseReport, name: str) -> CheckOutcome:
    for check in report.checks:
        if check.name == name:
            return check
    raise AssertionError(f"Check {name!r} not found in report")


def test_real_repository_passes_cleanly() -> None:
    report = verify_release(REPO_ROOT, strict=True)
    assert report.ready is True
    assert report.fail_count == 0
    assert report.warn_count == 0
    assert report.passed_count == 5
    assert [c.name for c in report.checks] == [
        "python_syntax",
        "json_configs",
        "no_secrets_in_repo",
        "required_files",
        "no_external_cdns",
    ]
    assert all(c.status == "pass" for c in report.checks)


def test_dataclasses_frozen_and_serialization() -> None:
    outcome = CheckOutcome(name="python_syntax", status="pass", detail="ok")
    with pytest.raises(FrozenInstanceError):
        outcome.status = "fail"  # type: ignore[misc]

    with pytest.raises(ValueError):
        CheckOutcome(name="bad", status="unknown", detail="invalid")  # type: ignore[arg-type]

    assert outcome.to_dict() == {
        "name": "python_syntax",
        "status": "pass",
        "detail": "ok",
    }

    report = ReleaseReport(
        ready=True,
        repo_root="/tmp/demo",
        passed_count=1,
        warn_count=0,
        fail_count=0,
        checks=[outcome],
    )
    assert report.to_dict() == {
        "ready": True,
        "repo_root": "/tmp/demo",
        "passed_count": 1,
        "warn_count": 0,
        "fail_count": 0,
        "checks": [{"name": "python_syntax", "status": "pass", "detail": "ok"}],
    }


def test_synthetic_valid_repo_passes(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    report = verify_release(repo, strict=True)
    assert report.ready is True
    assert report.fail_count == 0
    assert report.warn_count == 0
    assert report.passed_count == 5


def test_python_syntax_failure(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / "core" / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    report = verify_release(repo)
    assert report.ready is False
    assert report.fail_count == 1
    outcome = _check_by_name(report, "python_syntax")
    assert outcome.status == "fail"
    assert "core/broken.py" in outcome.detail


def test_invalid_json_config_failure(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / "config" / "broken.json").write_text('{"lanes": [1, 2, }', encoding="utf-8")

    report = verify_release(repo)
    assert report.ready is False
    assert report.fail_count == 1
    outcome = _check_by_name(report, "json_configs")
    assert outcome.status == "fail"
    assert "config/broken.json" in outcome.detail


def test_private_key_leak_failure(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    # Assemble header dynamically so this test file itself does not match the scanner.
    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "leaked.pem").write_text(
        f"{pem_header}\nMIIEowIBAAKCAQEAnFakeKeyData\n",
        encoding="utf-8",
    )

    report = verify_release(repo)
    assert report.ready is False
    outcome = _check_by_name(report, "no_secrets_in_repo")
    assert outcome.status == "fail"
    assert "docs/leaked.pem" in outcome.detail


def test_committed_env_file_failure_allows_example(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / ".env").write_text("SECRET=123\n", encoding="utf-8")

    report = verify_release(repo)
    assert report.ready is False
    outcome = _check_by_name(report, "no_secrets_in_repo")
    assert outcome.status == "fail"
    assert ".env" in outcome.detail
    assert ".env.example" not in outcome.detail


def test_missing_required_files_failure(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / "README.md").unlink()
    (repo / "requirements-cpu.txt").unlink()

    report = verify_release(repo)
    assert report.ready is False
    outcome = _check_by_name(report, "required_files")
    assert outcome.status == "fail"
    assert "README.md" in outcome.detail
    assert "requirements.txt or requirements-cpu.txt" in outcome.detail


@pytest.mark.parametrize(
    "cdn_host",
    ["cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com"],
)
def test_external_cdn_tag_failure(tmp_path: Path, cdn_host: str) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / "dashboard" / "templates" / "base.html").write_text(
        f'<script src="https://{cdn_host}/npm/chart.js"></script>\n',
        encoding="utf-8",
    )

    report = verify_release(repo)
    assert report.ready is False
    outcome = _check_by_name(report, "no_external_cdns")
    assert outcome.status == "fail"
    assert "dashboard/templates/base.html" in outcome.detail
    assert cdn_host in outcome.detail


def test_strict_mode_treats_warnings_as_failures(tmp_path: Path) -> None:
    repo = _create_valid_repo(tmp_path)
    (repo / "dashboard" / "templates" / "base.html").unlink()
    (repo / "dashboard" / "templates").rmdir()

    non_strict = verify_release(repo, strict=False)
    assert non_strict.ready is True
    assert non_strict.warn_count == 1
    assert non_strict.fail_count == 0
    assert _check_by_name(non_strict, "no_external_cdns").status == "warn"

    strict_report = verify_release(repo, strict=True)
    assert strict_report.ready is False
    assert strict_report.warn_count == 1
    assert strict_report.fail_count == 0

    assert main(["--repo-root", str(repo)]) == 0
    assert main(["--repo-root", str(repo), "--strict"]) == 1


def test_cli_json_output_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _create_valid_repo(tmp_path)

    exit_ok = main(["--repo-root", str(repo), "--json"])
    assert exit_ok == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is True
    assert payload["passed_count"] == 5
    assert payload["warn_count"] == 0
    assert payload["fail_count"] == 0
    assert len(payload["checks"]) == 5

    (repo / "config" / "bad.json").write_text("{not-json", encoding="utf-8")
    exit_fail = main(["--repo-root", str(repo), "--json"])
    assert exit_fail == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["ready"] is False
    assert fail_payload["fail_count"] == 1


def test_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--repo-root" in proc.stdout
    assert "--strict" in proc.stdout
    assert "--json" in proc.stdout
