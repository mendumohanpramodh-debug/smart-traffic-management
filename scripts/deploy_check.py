#!/usr/bin/env python3
"""Production preflight deployment readiness checker.

Runs real-world checks before starting Smart Traffic Management in production:
  - Python version (>= 3.10)
  - config/system_config.json readability and schema validity
  - Writable runtime directories (logs, output, uploads, data)
  - Production security environment variables (TRAFFIC_SECRET_KEY,
    TRAFFIC_ADMIN_PASSWORD, TRAFFIC_COOKIE_SECURE)
  - SQLite database connectivity and integrity

Usage:
    python3 scripts/deploy_check.py
    python3 scripts/deploy_check.py --strict
    python3 scripts/deploy_check.py --json
    python3 scripts/deploy_check.py --strict --json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import ConfigError, load_config  # noqa: E402

MIN_PYTHON = (3, 10)
MIN_SECRET_KEY_LEN = 32
MIN_ADMIN_PASSWORD_LEN = 12

DEFAULT_SECRET_PLACEHOLDERS = {
    "replace-with-64-hex-characters",
    "changeme",
    "change-me",
    "secret",
    "secret-key",
    "dev",
    "development",
    "default",
    "test",
    "test-secret-key",
}

WEAK_ADMIN_PASSWORDS = {
    "admin",
    "admin123",
    "password",
    "password123",
    "123456",
    "12345678",
    "1234567890",
    "qwerty",
    "changeme",
    "changeme!123",
    "default",
    "root",
    "traffic",
    "secret",
    "letmein",
    "welcome",
}


@dataclass
class CheckResult:
    name: str
    status: str  # "PASS", "WARN", or "FAIL"
    message: str
    details: dict[str, Any] = field(default_factory=dict)


def _resolve_path(value: str | os.PathLike, root: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (root / path)


def check_python_version(version_info: tuple[int, ...] | None = None) -> CheckResult:
    ver = tuple(version_info[:3]) if version_info is not None else tuple(sys.version_info[:3])
    ver_str = ".".join(str(part) for part in ver)
    min_str = ".".join(str(part) for part in MIN_PYTHON)
    if ver[:2] >= MIN_PYTHON:
        return CheckResult(
            name="python_version",
            status="PASS",
            message=f"Python {ver_str} (>= {min_str} required)",
            details={"version": ver_str, "minimum": min_str},
        )
    return CheckResult(
        name="python_version",
        status="FAIL",
        message=f"Python {ver_str} is below minimum required {min_str}",
        details={"version": ver_str, "minimum": min_str},
    )


def check_config(config_path: Path) -> tuple[CheckResult, dict[str, Any] | None]:
    if not config_path.exists():
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Config file not found: {config_path}",
                details={"path": str(config_path)},
            ),
            None,
        )
    if not config_path.is_file():
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Config path is not a file: {config_path}",
                details={"path": str(config_path)},
            ),
            None,
        )
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Config file is not readable ({config_path}): {exc}",
                details={"path": str(config_path), "error": str(exc)},
            ),
            None,
        )

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Invalid JSON in {config_path}: {exc}",
                details={"path": str(config_path), "error": str(exc)},
            ),
            None,
        )

    if not isinstance(parsed, dict):
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Config file must contain a JSON object: {config_path}",
                details={"path": str(config_path)},
            ),
            None,
        )

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        return (
            CheckResult(
                name="config",
                status="FAIL",
                message=f"Config schema validation failed: {exc}",
                details={"path": str(config_path), "error": str(exc)},
            ),
            None,
        )

    return (
        CheckResult(
            name="config",
            status="PASS",
            message=f"Configuration readable and valid: {config_path}",
            details={"path": str(config_path), "lanes": sorted(config.get("lanes", {}).keys())},
        ),
        config,
    )


def _is_dir_writable(path: Path) -> tuple[bool, str]:
    if not path.exists():
        return False, "directory does not exist"
    if not path.is_dir():
        return False, "path is not a directory"
    try:
        with tempfile.NamedTemporaryFile(dir=path, prefix=".deploy_check_", delete=True) as probe:
            probe.write(b"ok")
            probe.flush()
        return True, "writable"
    except OSError as exc:
        return False, f"not writable: {exc}"


def check_runtime_dirs(root: Path, config: dict[str, Any] | None = None) -> CheckResult:
    candidates: list[tuple[str, Path]] = []
    if config:
        db_parent = _resolve_path(config.get("database", {}).get("path", "data/traffic.db"), root).parent
        candidates.extend(
            [
                ("logs", _resolve_path(config.get("logging", {}).get("dir", "logs"), root)),
                ("output", _resolve_path(config.get("uploads", {}).get("output_dir", "output"), root)),
                ("uploads", _resolve_path(config.get("uploads", {}).get("dir", "uploads"), root)),
                ("data", db_parent),
            ]
        )
    else:
        for name in ("logs", "output", "uploads", "data"):
            candidates.append((name, root / name))

    # Deduplicate by resolved path while preserving order
    seen: set[Path] = set()
    checked: list[dict[str, Any]] = []
    failures: list[str] = []

    for label, directory in candidates:
        resolved = directory.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        ok, reason = _is_dir_writable(directory)
        checked.append({"name": label, "path": str(directory), "writable": ok, "reason": reason})
        if not ok:
            failures.append(f"{label} ({directory}): {reason}")

    if failures:
        return CheckResult(
            name="runtime_dirs",
            status="FAIL",
            message=f"Runtime directory check failed: {'; '.join(failures)}",
            details={"directories": checked},
        )
    return CheckResult(
        name="runtime_dirs",
        status="PASS",
        message=f"All {len(checked)} runtime directories exist and are writable",
        details={"directories": checked},
    )


def _is_weak_secret(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return "TRAFFIC_SECRET_KEY is not set"
    lowered = stripped.lower()
    if lowered in DEFAULT_SECRET_PLACEHOLDERS or "replace-with" in lowered or "changeme" in lowered:
        return "TRAFFIC_SECRET_KEY uses a default/placeholder value"
    if len(stripped) < MIN_SECRET_KEY_LEN:
        return f"TRAFFIC_SECRET_KEY is too short ({len(stripped)} chars; minimum {MIN_SECRET_KEY_LEN})"
    return None


def _is_weak_password(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return "TRAFFIC_ADMIN_PASSWORD is not set"
    lowered = stripped.lower()
    if lowered in WEAK_ADMIN_PASSWORDS:
        return "TRAFFIC_ADMIN_PASSWORD uses a weak/default password"
    if len(stripped) < MIN_ADMIN_PASSWORD_LEN:
        return f"TRAFFIC_ADMIN_PASSWORD is too short ({len(stripped)} chars; minimum {MIN_ADMIN_PASSWORD_LEN})"
    classes = sum(
        [
            any(c.islower() for c in stripped),
            any(c.isupper() for c in stripped),
            any(c.isdigit() for c in stripped),
            any(not c.isalnum() for c in stripped),
        ]
    )
    if classes < 2:
        return "TRAFFIC_ADMIN_PASSWORD lacks character variety (use mixed case, digits, or symbols)"
    return None


def check_security_env(
    env: Mapping[str, str] | None = None,
    *,
    config: dict[str, Any] | None = None,
    strict: bool = False,
) -> CheckResult:
    source_env = os.environ if env is None else env
    issues: list[str] = []

    secret_key = source_env.get("TRAFFIC_SECRET_KEY", "")
    if not secret_key and config:
        secret_key = str(config.get("security", {}).get("secret_key", "") or "")
    secret_issue = _is_weak_secret(secret_key)
    if secret_issue:
        issues.append(secret_issue)

    admin_password = source_env.get("TRAFFIC_ADMIN_PASSWORD", "")
    password_issue = _is_weak_password(admin_password)
    if password_issue:
        issues.append(password_issue)

    cookie_secure = source_env.get("TRAFFIC_COOKIE_SECURE", "").strip()
    if cookie_secure != "1":
        issues.append("TRAFFIC_COOKIE_SECURE is not enabled (set TRAFFIC_COOKIE_SECURE=1 behind TLS)")

    if not issues:
        return CheckResult(
            name="security_env",
            status="PASS",
            message="Production security environment variables are properly configured",
            details={"strict": strict, "issues": []},
        )

    status = "FAIL" if strict else "WARN"
    return CheckResult(
        name="security_env",
        status=status,
        message="; ".join(issues),
        details={"strict": strict, "issues": issues},
    )


def check_database(
    root: Path,
    config: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    source_env = os.environ if env is None else env
    raw_db = source_env.get("TRAFFIC_DB_PATH")
    if not raw_db:
        raw_db = (config or {}).get("database", {}).get("path", "data/traffic.db")
    db_path = _resolve_path(raw_db, root)

    if db_path.exists():
        if not db_path.is_file():
            return CheckResult(
                name="database",
                status="FAIL",
                message=f"Database path exists but is not a file: {db_path}",
                details={"path": str(db_path)},
            )
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            ping = conn.execute("SELECT 1").fetchone()
            if not ping or ping[0] != 1:
                return CheckResult(
                    name="database",
                    status="FAIL",
                    message=f"SQLite connectivity check returned unexpected result for {db_path}",
                    details={"path": str(db_path)},
                )
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            messages = [row[0] for row in rows]
            if messages != ["ok"]:
                return CheckResult(
                    name="database",
                    status="FAIL",
                    message=f"SQLite integrity check failed for {db_path}: {', '.join(messages)}",
                    details={"path": str(db_path), "integrity_check": messages},
                )
            return CheckResult(
                name="database",
                status="PASS",
                message=f"SQLite database connected and passed integrity check: {db_path}",
                details={
                    "path": str(db_path),
                    "exists": True,
                    "sqlite_version": sqlite3.sqlite_version,
                    "integrity_check": "ok",
                },
            )
        except sqlite3.Error as exc:
            return CheckResult(
                name="database",
                status="FAIL",
                message=f"SQLite database error ({db_path}): {exc}",
                details={"path": str(db_path), "error": str(exc)},
            )
        finally:
            if conn is not None:
                conn.close()

    # Database file does not exist yet (fresh deployment prior to first boot):
    # verify parent directory is writable and SQLite driver works.
    parent = db_path.parent
    writable, reason = _is_dir_writable(parent)
    if not writable:
        return CheckResult(
            name="database",
            status="FAIL",
            message=f"Database not initialized and parent directory unavailable ({parent}): {reason}",
            details={"path": str(db_path), "exists": False, "parent": str(parent), "reason": reason},
        )
    conn = None
    try:
        conn = sqlite3.connect(":memory:", timeout=5)
        conn.execute("SELECT 1").fetchone()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            return CheckResult(
                name="database",
                status="FAIL",
                message="SQLite runtime integrity check failed",
                details={"path": str(db_path), "exists": False},
            )
    except sqlite3.Error as exc:
        return CheckResult(
            name="database",
            status="FAIL",
            message=f"SQLite runtime error: {exc}",
            details={"path": str(db_path), "exists": False, "error": str(exc)},
        )
    finally:
        if conn is not None:
            conn.close()

    return CheckResult(
        name="database",
        status="PASS",
        message=f"SQLite ready (database will be initialized on first start at {db_path})",
        details={
            "path": str(db_path),
            "exists": False,
            "sqlite_version": sqlite3.sqlite_version,
        },
    )


def run_checks(
    *,
    root: Path | None = None,
    config_path: Path | None = None,
    strict: bool = False,
    env: Mapping[str, str] | None = None,
    version_info: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    effective_root = (root or ROOT).resolve()
    source_env = os.environ if env is None else env

    if config_path is None:
        raw_cfg = source_env.get("TRAFFIC_CONFIG") or "config/system_config.json"
        effective_config_path = _resolve_path(raw_cfg, effective_root)
    else:
        effective_config_path = _resolve_path(config_path, effective_root)

    results: list[CheckResult] = []
    results.append(check_python_version(version_info=version_info))

    cfg_result, config = check_config(effective_config_path)
    results.append(cfg_result)

    results.append(check_runtime_dirs(effective_root, config=config))
    results.append(check_security_env(source_env, config=config, strict=strict))
    results.append(check_database(effective_root, config=config, env=source_env))

    counts = {
        "pass": sum(1 for r in results if r.status == "PASS"),
        "warn": sum(1 for r in results if r.status == "WARN"),
        "fail": sum(1 for r in results if r.status == "FAIL"),
    }
    ok = counts["fail"] == 0 and (not strict or counts["warn"] == 0)

    return {
        "ok": ok,
        "strict": strict,
        "summary": counts,
        "checks": [asdict(r) for r in results],
    }


def format_table(report: dict[str, Any]) -> str:
    checks = report["checks"]
    name_width = max(len("CHECK"), *(len(c["name"]) for c in checks))
    status_width = max(len("STATUS"), *(len(c["status"]) for c in checks))

    header = f"{'CHECK':<{name_width}}  {'STATUS':<{status_width}}  MESSAGE"
    separator = f"{'-' * name_width}  {'-' * status_width}  {'-' * 40}"
    lines = [header, separator]
    for check in checks:
        lines.append(f"{check['name']:<{name_width}}  {check['status']:<{status_width}}  {check['message']}")

    summary = report["summary"]
    overall = "PASS" if report["ok"] else "FAIL"
    mode = "strict" if report["strict"] else "standard"
    lines.append(separator)
    lines.append(
        f"Overall: {overall} ({mode} mode) — "
        f"{summary['pass']} passed, {summary['warn']} warnings, {summary['fail']} failed"
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run production preflight readiness checks for Smart Traffic Management."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to system_config.json (defaults to TRAFFIC_CONFIG or config/system_config.json)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Project root directory for resolving relative paths",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail on warnings (including missing/weak production security environment variables)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_checks(root=args.root, config_path=args.config, strict=args.strict)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
