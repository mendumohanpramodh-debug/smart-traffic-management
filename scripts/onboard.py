"""Developer and operator onboarding wizard for Smart Traffic Management.

Checks environment readiness and generates a secure ``.env`` configuration file
using only the Python standard library so it can run before project
dependencies are installed.

Examples::

    python scripts/onboard.py
    python scripts/onboard.py --non-interactive --mode cpu
    python scripts/onboard.py --dry-run --non-interactive --json
    python scripts/onboard.py --non-interactive --env-file .env --force
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

MIN_PYTHON: tuple[int, int] = (3, 10)
SUPPORTED_MODES: tuple[str, ...] = ("cpu", "demo", "rtsp")
SECRET_KEYS: tuple[str, ...] = (
    "TRAFFIC_SECRET_KEY",
    "TRAFFIC_ADMIN_PASSWORD",
    "TRAFFIC_API_KEY",
)
REQUIRED_PACKAGES: tuple[str, ...] = (
    "flask",
    "werkzeug",
    "itsdangerous",
    "numpy",
)
OPTIONAL_PACKAGES: tuple[str, ...] = (
    "cv2",
    "shapely",
    "ultralytics",
    "gunicorn",
)
REDACTED = "***REDACTED***"

_MODE_PRESETS: dict[str, dict[str, str]] = {
    "cpu": {
        "TRAFFIC_CAMERA_SOURCE": "data/demo.mp4",
        "TRAFFIC_MODEL": "models/yolo11n.pt",
        "TRAFFIC_DEVICE": "cpu",
        "TRAFFIC_DETECTION_INTERVAL": "2",
    },
    "demo": {
        "TRAFFIC_CAMERA_SOURCE": "data/demo.mp4",
        "TRAFFIC_MODEL": "models/yolo11m.pt",
        "TRAFFIC_DEVICE": "auto",
        "TRAFFIC_DETECTION_INTERVAL": "1",
    },
    "rtsp": {
        "TRAFFIC_CAMERA_SOURCE": "rtsp://camera-host:554/stream",
        "TRAFFIC_MODEL": "models/yolo11m.pt",
        "TRAFFIC_DEVICE": "auto",
        "TRAFFIC_DETECTION_INTERVAL": "1",
    },
}


def _check_package(module_name: str) -> bool:
    """Return True if *module_name* is discoverable without importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _is_path_writable(target: Path) -> bool:
    """Check whether *target* (or its nearest existing parent) is writable.

    Does not create any files or directories on disk.
    """
    resolved = target.expanduser()
    if resolved.exists():
        return resolved.is_dir() and os.access(resolved, os.W_OK | os.X_OK)

    probe = resolved.parent
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            return False
        probe = parent
    return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)


def _check_sqlite() -> dict[str, Any]:
    """Verify stdlib sqlite3 can open an in-memory connection."""
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"ok": True, "version": sqlite3.sqlite_version}
    except sqlite3.Error as exc:
        return {"ok": False, "version": getattr(sqlite3, "sqlite_version", ""), "error": str(exc)}


def check_environment(
    env_file: Path | str = ".env",
    data_dir: Path | str = "data",
) -> dict[str, Any]:
    """Inspect local environment readiness without modifying the filesystem."""
    env_path = Path(env_file)
    data_path = Path(data_dir)

    py_ok = sys.version_info >= MIN_PYTHON
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    required_status = {pkg: _check_package(pkg) for pkg in REQUIRED_PACKAGES}
    optional_status = {pkg: _check_package(pkg) for pkg in OPTIONAL_PACKAGES}
    sqlite_status = _check_sqlite()
    data_writable = _is_path_writable(data_path)

    ready = py_ok and sqlite_status["ok"] and data_writable and all(required_status.values())

    return {
        "ready": ready,
        "python": {
            "version": py_version,
            "minimum": f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
            "ok": py_ok,
        },
        "sqlite": sqlite_status,
        "packages": {
            "required": required_status,
            "optional": optional_status,
            "missing_required": [pkg for pkg, present in required_status.items() if not present],
            "missing_optional": [pkg for pkg, present in optional_status.items() if not present],
        },
        "data_dir": {
            "path": str(data_path),
            "exists": data_path.exists(),
            "writable": data_writable,
        },
        "env_file": {
            "path": str(env_path),
            "exists": env_path.exists(),
        },
    }


def build_env_content(
    mode: str = "cpu",
    *,
    data_dir: Path | str = "data",
    admin_user: str = "admin",
    host: str = "127.0.0.1",
    port: int = 5000,
    camera_source: str | None = None,
) -> str:
    """Build a ``.env`` configuration string with fresh random secrets."""
    if mode not in _MODE_PRESETS:
        supported = ", ".join(SUPPORTED_MODES)
        raise ValueError(f"Unsupported mode {mode!r}; expected one of: {supported}")

    preset = _MODE_PRESETS[mode]
    data_path = Path(data_dir)
    db_path = (data_path / "traffic.db").as_posix()

    resolved_camera = camera_source if camera_source is not None else preset["TRAFFIC_CAMERA_SOURCE"]
    if camera_source is None and mode in ("cpu", "demo"):
        resolved_camera = (data_path / "demo.mp4").as_posix()

    secret_key = secrets.token_urlsafe(32)
    admin_password = secrets.token_urlsafe(32)
    api_key = secrets.token_urlsafe(32)

    lines = [
        "# Generated by scripts/onboard.py — keep this file private (0600).",
        f"# Onboarding mode: {mode}",
        "",
        "# Bootstrap admin account (stored hashed in SQLite on first start)",
        f"TRAFFIC_ADMIN_USER={admin_user}",
        f"TRAFFIC_ADMIN_PASSWORD={admin_password}",
        "",
        "# Session signing key and machine API key",
        f"TRAFFIC_SECRET_KEY={secret_key}",
        f"TRAFFIC_API_KEY={api_key}",
        "",
        "# Network",
        f"TRAFFIC_HOST={host}",
        f"TRAFFIC_PORT={port}",
        "TRAFFIC_COOKIE_SECURE=0",
        "TRAFFIC_TRUST_PROXY=0",
        "",
        "# Capture source",
        f"TRAFFIC_CAMERA_SOURCE={resolved_camera}",
        "",
        "# Detector and runtime",
        f"TRAFFIC_MODEL={preset['TRAFFIC_MODEL']}",
        "TRAFFIC_CONFIDENCE=0.35",
        f"TRAFFIC_DEVICE={preset['TRAFFIC_DEVICE']}",
        f"TRAFFIC_DETECTION_INTERVAL={preset['TRAFFIC_DETECTION_INTERVAL']}",
        f"TRAFFIC_DB_PATH={db_path}",
        "TRAFFIC_LOG_LEVEL=INFO",
        "",
    ]
    return "\n".join(lines)


def redact_env_content(content: str) -> str:
    """Return *content* with secret values replaced by a redaction marker."""
    redacted_lines: list[str] = []
    for line in content.splitlines():
        replaced = False
        for key in SECRET_KEYS:
            prefix = f"{key}="
            if line.startswith(prefix):
                redacted_lines.append(f"{prefix}{REDACTED}")
                replaced = True
                break
        if not replaced:
            redacted_lines.append(line)
    suffix = "\n" if content.endswith("\n") else ""
    return "\n".join(redacted_lines) + suffix


def _write_secure_file(path: Path, content: str) -> int | None:
    """Write *content* to *path* with ``0o600`` permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(path, flags, 0o600)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(content)
        os.chmod(path, 0o600)
        return os.stat(path).st_mode & 0o777

    path.write_text(content, encoding="utf-8")
    return None


def _prompt(prompt_text: str, default: str, input_fn: Callable[[str], str]) -> str:
    try:
        answer = input_fn(f"{prompt_text} [{default}]: ").strip()
    except EOFError:
        return default
    return answer or default


def run_onboarding(
    env_file: Path | str = ".env",
    data_dir: Path | str = "data",
    mode: str = "cpu",
    non_interactive: bool = False,
    dry_run: bool = False,
    force: bool = False,
    input_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Execute the onboarding flow and return a secret-redacted summary dict."""
    if mode not in _MODE_PRESETS:
        supported = ", ".join(SUPPORTED_MODES)
        return {
            "ok": False,
            "status": "invalid_mode",
            "error": f"Unsupported mode {mode!r}; expected one of: {supported}",
            "wrote_env": False,
            "dry_run": dry_run,
            "secrets_redacted": True,
        }

    camera_source: str | None = None
    selected_mode = mode
    selected_data_dir = Path(data_dir)
    env_path = Path(env_file)

    interactive = (not non_interactive) and (input_fn is not None or sys.stdin.isatty())
    if interactive:
        reader = input_fn or input
        chosen_mode = _prompt("Select mode (cpu/demo/rtsp)", selected_mode, reader).lower()
        if chosen_mode in _MODE_PRESETS:
            selected_mode = chosen_mode
        chosen_data = _prompt("Data directory", str(selected_data_dir), reader)
        selected_data_dir = Path(chosen_data)
        if selected_mode == "rtsp":
            camera_source = _prompt(
                "RTSP camera URL",
                _MODE_PRESETS["rtsp"]["TRAFFIC_CAMERA_SOURCE"],
                reader,
            )

    environment = check_environment(env_file=env_path, data_dir=selected_data_dir)
    existed_before = env_path.exists()

    if existed_before and not force and not dry_run:
        return {
            "ok": False,
            "status": "exists",
            "error": f"{env_path} already exists; pass --force to overwrite.",
            "mode": selected_mode,
            "env_file": str(env_path),
            "data_dir": str(selected_data_dir),
            "wrote_env": False,
            "dry_run": False,
            "secrets_redacted": True,
            "environment": environment,
        }

    content = build_env_content(
        mode=selected_mode,
        data_dir=selected_data_dir,
        camera_source=camera_source,
    )
    redacted_preview = redact_env_content(content)

    if dry_run:
        return {
            "ok": True,
            "status": "dry_run",
            "mode": selected_mode,
            "env_file": str(env_path),
            "data_dir": str(selected_data_dir),
            "wrote_env": False,
            "dry_run": True,
            "would_overwrite": existed_before,
            "secrets_generated": list(SECRET_KEYS),
            "secrets_redacted": True,
            "preview": redacted_preview,
            "environment": environment,
        }

    try:
        selected_data_dir.mkdir(parents=True, exist_ok=True)
        file_mode = _write_secure_file(env_path, content)
    except OSError as exc:
        return {
            "ok": False,
            "status": "error",
            "error": str(exc),
            "mode": selected_mode,
            "env_file": str(env_path),
            "data_dir": str(selected_data_dir),
            "wrote_env": False,
            "dry_run": False,
            "secrets_redacted": True,
            "environment": environment,
        }

    return {
        "ok": True,
        "status": "overwritten" if existed_before else "created",
        "mode": selected_mode,
        "env_file": str(env_path),
        "data_dir": str(selected_data_dir),
        "permissions": oct(file_mode) if file_mode is not None else None,
        "wrote_env": True,
        "dry_run": False,
        "secrets_generated": list(SECRET_KEYS),
        "secrets_redacted": True,
        "preview": redacted_preview,
        "environment": environment,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onboard.py",
        description="Smart Traffic Management developer/operator onboarding wizard.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run without interactive prompts, using flags and defaults.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check environment and preview redacted .env output without writing files.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Target .env file path (default: .env).",
    )
    parser.add_argument(
        "--data-dir",
        default="data",
        help="Data directory path for SQLite DB and media (default: data).",
    )
    parser.add_argument(
        "--mode",
        choices=SUPPORTED_MODES,
        default="cpu",
        help="Deployment profile preset (default: cpu).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing .env file if present.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON summary (with secrets redacted).",
    )
    return parser


def _format_human_summary(result: dict[str, Any]) -> str:
    env = result.get("environment", {})
    py_info = env.get("python", {})
    pkgs = env.get("packages", {})
    missing_req = pkgs.get("missing_required", [])
    missing_opt = pkgs.get("missing_optional", [])

    lines = [
        f"Onboarding status: {result.get('status')}",
        f"Mode: {result.get('mode', 'unknown')}",
        f"Python: {py_info.get('version', 'unknown')} ({'OK' if py_info.get('ok') else 'BELOW MINIMUM'})",
        f"Data directory: {result.get('data_dir', '')}",
        f"Env file: {result.get('env_file', '')}",
    ]
    if missing_req:
        lines.append(f"Missing required packages: {', '.join(missing_req)}")
    if missing_opt:
        lines.append(f"Missing optional packages: {', '.join(missing_opt)}")
    if result.get("permissions"):
        lines.append(f"File permissions: {result['permissions']}")
    if result.get("error"):
        lines.append(f"Error: {result['error']}")
    if result.get("dry_run") and result.get("preview"):
        lines.append("")
        lines.append("Redacted .env preview:")
        lines.append(result["preview"].rstrip("\n"))
    elif result.get("wrote_env"):
        lines.append("Secrets were generated with secrets.token_urlsafe(32) and redacted from stdout.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success or 1 on error."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    result = run_onboarding(
        env_file=args.env_file,
        data_dir=args.data_dir,
        mode=args.mode,
        non_interactive=args.non_interactive,
        dry_run=args.dry_run,
        force=args.force,
    )

    if args.json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(_format_human_summary(result))

    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
