#!/usr/bin/env python3
"""Turnkey bootstrap script for Smart Traffic Management.

Prepares a freshly cloned repository for local development, demo evaluation,
or production deployment using only the Python standard library so it can run
before ``pip install``:

    python scripts/setup.py                      # dev defaults
    python scripts/setup.py --mode prod          # secure cookies + trusted proxy
    python scripts/setup.py --mode demo          # disables live capture worker
    python scripts/setup.py --dry-run            # preview without writing
    python scripts/setup.py --check              # verify readiness (exit 0/1)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RUNTIME_DIRS: tuple[str, ...] = (
    "data",
    "data/violations",
    "logs",
    "uploads",
    "output",
    "models",
)

DEFAULT_ENV_EXAMPLE = ".env.example"
DEFAULT_ENV_FILE = ".env"
DEFAULT_CONFIG_FILE = "config/system_config.json"

MODES: tuple[str, ...] = ("dev", "prod", "demo")

DIR_MODE = 0o755
ENV_FILE_MODE = 0o600
SECRET_KEY_BYTES = 32  # 64 lowercase hex characters (256 bits)
ADMIN_PASSWORD_LENGTH = 24
# Avoid quotes, backslashes, whitespace, $, `, and # so values are safe in
# both .env parsers and POSIX shells.
PASSWORD_SYMBOLS = "!@%^&*-_=+"

_ENV_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def generate_secret_key() -> str:
    """Return a cryptographically secure 64-character hex secret key."""
    return secrets.token_hex(SECRET_KEY_BYTES)


def generate_admin_password(length: int = ADMIN_PASSWORD_LENGTH) -> str:
    """Return a strong random password safe for .env files."""
    if length < 12:
        raise ValueError("Admin password length must be at least 12 characters")

    rng = secrets.SystemRandom()
    required = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(PASSWORD_SYMBOLS),
    ]
    alphabet = string.ascii_letters + string.digits + PASSWORD_SYMBOLS
    rest = [secrets.choice(alphabet) for _ in range(length - len(required))]
    chars = required + rest
    rng.shuffle(chars)
    return "".join(chars)


def mode_overrides(mode: str) -> dict[str, str]:
    """Return environment variable overrides for the requested deployment mode."""
    if mode == "prod":
        return {
            "TRAFFIC_COOKIE_SECURE": "1",
            "TRAFFIC_TRUST_PROXY": "1",
        }
    if mode == "demo":
        return {
            "TRAFFIC_COOKIE_SECURE": "0",
            "TRAFFIC_TRUST_PROXY": "0",
            "TRAFFIC_DISABLE_WORKER": "1",
        }
    if mode == "dev":
        return {
            "TRAFFIC_COOKIE_SECURE": "0",
            "TRAFFIC_TRUST_PROXY": "0",
        }
    raise ValueError(f"Unsupported mode: {mode!r}")


def render_env_content(template: str, updates: dict[str, str]) -> str:
    """Apply key=value updates to a .env template, preserving comments and order."""
    seen: set[str] = set()
    output_lines: list[str] = []

    for raw_line in template.splitlines():
        match = _ENV_LINE_RE.match(raw_line)
        if match and match.group(1) in updates:
            key = match.group(1)
            output_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            output_lines.append(raw_line)

    missing = [key for key in updates if key not in seen]
    if missing:
        if output_lines and output_lines[-1] != "":
            output_lines.append("")
        for key in missing:
            output_lines.append(f"{key}={updates[key]}")

    return "\n".join(output_lines) + "\n"


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file into a dictionary."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def write_env_file_secure(path: Path, content: str) -> None:
    """Atomically write a .env file with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(tmp_path, flags, ENV_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if os.name == "posix":
            os.chmod(tmp_path, ENV_FILE_MODE)
        os.replace(tmp_path, path)
        if os.name == "posix":
            os.chmod(path, ENV_FILE_MODE)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_runtime_dirs(root: Path, *, dry_run: bool = False) -> list[tuple[Path, str]]:
    """Create required runtime directories with clean permissions."""
    results: list[tuple[Path, str]] = []
    for rel in RUNTIME_DIRS:
        target = root / rel
        if target.exists():
            if not target.is_dir():
                raise NotADirectoryError(f"Expected directory at {target}, found a file")
            results.append((target, "exists"))
            continue
        if dry_run:
            results.append((target, "would-create"))
        else:
            target.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                os.chmod(target, DIR_MODE)
            results.append((target, "created"))
    return results


def validate_config_json(config_path: Path) -> tuple[bool, str]:
    """Validate that config/system_config.json exists and contains a JSON object."""
    if not config_path.exists():
        return False, f"Config file not found: {config_path}"
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON in {config_path}: {exc}"
    except OSError as exc:
        return False, f"Unable to read {config_path}: {exc}"

    if not isinstance(parsed, dict):
        return False, f"Config file {config_path} must contain a JSON object"
    return True, f"Valid JSON config: {config_path}"


def resolve_path(root: Path, raw: str) -> Path:
    """Resolve a path relative to root unless already absolute."""
    path = Path(raw)
    return path if path.is_absolute() else root / path


def run_check(
    root: Path,
    env_path: Path,
    config_path: Path,
    *,
    mode: str | None = None,
    quiet: bool = False,
) -> int:
    """Verify runtime directories, .env configuration, and JSON config syntax."""
    failures: list[str] = []
    passes: list[str] = []

    for rel in RUNTIME_DIRS:
        target = root / rel
        if target.is_dir():
            passes.append(f"Directory ready: {rel}")
        else:
            failures.append(f"Missing runtime directory: {target}")

    if not env_path.exists():
        failures.append(f"Missing env file: {env_path}")
    else:
        if os.name == "posix":
            file_mode = stat.S_IMODE(env_path.stat().st_mode)
            if file_mode & 0o077:
                failures.append(
                    f"Insecure permissions on {env_path}: {oct(file_mode)} (expected 0o600)"
                )
            else:
                passes.append(f"Env file permissions OK ({oct(file_mode)}): {env_path}")

        env_values = parse_env_file(env_path)
        secret_key = env_values.get("TRAFFIC_SECRET_KEY", "")
        if not secret_key or secret_key == "replace-with-64-hex-characters" or not _HEX_64_RE.match(secret_key):
            failures.append("TRAFFIC_SECRET_KEY must be a 64-character hex string")
        else:
            passes.append("TRAFFIC_SECRET_KEY is configured (64 hex chars)")

        admin_password = env_values.get("TRAFFIC_ADMIN_PASSWORD", "")
        if not admin_password:
            failures.append("TRAFFIC_ADMIN_PASSWORD is empty")
        else:
            passes.append("TRAFFIC_ADMIN_PASSWORD is configured")

        if mode is not None:
            for key, expected in mode_overrides(mode).items():
                actual = env_values.get(key)
                if actual != expected:
                    failures.append(
                        f"Mode {mode!r} expects {key}={expected} (found {actual!r})"
                    )
                else:
                    passes.append(f"Mode {mode!r} setting OK: {key}={expected}")

    ok, config_msg = validate_config_json(config_path)
    if ok:
        passes.append(config_msg)
    else:
        failures.append(config_msg)

    if not quiet:
        for msg in passes:
            print(f"[OK] {msg}")
        for msg in failures:
            print(f"[FAIL] {msg}", file=sys.stderr)

    return 0 if not failures else 1


def run_setup(
    root: Path,
    env_path: Path,
    example_path: Path,
    config_path: Path,
    *,
    mode: str = "dev",
    force: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
) -> int:
    """Execute bootstrap setup: directories, .env generation, and config validation."""
    def log(message: str) -> None:
        if not quiet:
            print(message)

    # 1. Validate system_config.json syntax first so failures are surfaced clearly.
    config_ok, config_msg = validate_config_json(config_path)
    if not config_ok:
        if not quiet:
            print(f"[ERROR] {config_msg}", file=sys.stderr)
        return 1
    log(f"[OK] {config_msg}")

    # 2. Ensure required runtime directories exist.
    try:
        dir_results = ensure_runtime_dirs(root, dry_run=dry_run)
    except OSError as exc:
        if not quiet:
            print(f"[ERROR] Failed creating runtime directories: {exc}", file=sys.stderr)
        return 1

    for path, status in dir_results:
        rel = path.relative_to(root) if path.is_relative_to(root) else path
        if status == "created":
            log(f"[CREATED] Directory: {rel}")
        elif status == "would-create":
            log(f"[DRY-RUN] Would create directory: {rel}")
        else:
            log(f"[OK] Directory exists: {rel}")

    # 3. Generate .env from .env.example if absent or --force is set.
    if env_path.exists() and not force:
        log(f"[SKIP] Env file already exists (use --force to overwrite): {env_path}")
        return 0

    if not example_path.exists():
        if not quiet:
            print(f"[ERROR] Template file not found: {example_path}", file=sys.stderr)
        return 1

    secret_key = generate_secret_key()
    admin_password = generate_admin_password()
    updates = {
        "TRAFFIC_SECRET_KEY": secret_key,
        "TRAFFIC_ADMIN_PASSWORD": admin_password,
        **mode_overrides(mode),
    }

    template_text = example_path.read_text(encoding="utf-8")
    rendered = render_env_content(template_text, updates)

    if dry_run:
        action = "overwrite" if env_path.exists() else "create"
        log(f"[DRY-RUN] Would {action} {env_path} (mode={mode}, permissions=0600)")
        return 0

    write_env_file_secure(env_path, rendered)
    log(f"[CREATED] Wrote {env_path} (mode={mode}, permissions=0600)")
    log(
        f"[SECRET] Generated TRAFFIC_ADMIN_PASSWORD (shown once, saved in {env_path}): "
        f"{admin_password}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bootstrap runtime directories, .env secrets, and config validation."
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=None,
        help="deployment preset: dev (default), prod, or demo",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing .env file with newly generated secrets",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview actions without creating directories or writing files",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify directories, .env configuration, and config JSON without modifying files",
    )
    parser.add_argument(
        "--env-file",
        default=DEFAULT_ENV_FILE,
        help=f"path to target env file (default: {DEFAULT_ENV_FILE})",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="suppress output and never print generated secrets",
    )
    parser.add_argument(
        "--root",
        default=str(ROOT),
        help="project root directory (default: repository root)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    env_path = resolve_path(root, args.env_file)
    example_path = root / DEFAULT_ENV_EXAMPLE
    config_path = root / DEFAULT_CONFIG_FILE

    if args.check:
        return run_check(
            root=root,
            env_path=env_path,
            config_path=config_path,
            mode=args.mode,
            quiet=args.quiet,
        )

    return run_setup(
        root=root,
        env_path=env_path,
        example_path=example_path,
        config_path=config_path,
        mode=args.mode or "dev",
        force=args.force,
        dry_run=args.dry_run,
        quiet=args.quiet,
    )


if __name__ == "__main__":
    raise SystemExit(main())
