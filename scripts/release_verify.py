"""Full-stack release readiness verifier CLI.

Runs fast, deterministic, read-only release gates using only the Python
standard library:

    python3 scripts/release_verify.py
    python3 scripts/release_verify.py --strict --json
    python3 scripts/release_verify.py --repo-root /path/to/repo
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Literal, Sequence

CheckStatus = Literal["pass", "warn", "fail"]

VALID_STATUSES: frozenset[str] = frozenset({"pass", "warn", "fail"})

PYTHON_SOURCE_DIRS: tuple[str, ...] = (
    "core",
    "detection",
    "signal_control",
    "dashboard",
    "scripts",
)
PYTHON_ROOT_FILES: tuple[str, ...] = ("main.py", "wsgi.py")

REQUIRED_EXACT_FILES: tuple[str, ...] = (
    "README.md",
    "main.py",
    "config/system_config.json",
)
REQUIRED_ANY_REQUIREMENTS: tuple[str, ...] = (
    "requirements.txt",
    "requirements-cpu.txt",
)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".idx",
        "node_modules",
        "models",
        "uploads",
        "output",
        "logs",
        "data",
    }
)

BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pt",
        ".pth",
        ".onnx",
        ".bin",
        ".mp4",
        ".avi",
        ".mov",
        ".mkv",
        ".webm",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".bmp",
        ".ico",
        ".webp",
        ".svgz",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".dylib",
        ".exe",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
    }
)

MAX_SECRET_SCAN_BYTES: int = 2 * 1024 * 1024

PRIVATE_KEY_PATTERN: re.Pattern[str] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
)
EXTERNAL_CDN_PATTERN: re.Pattern[str] = re.compile(
    r"(?:cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com|unpkg\.com)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CheckOutcome:
    """Result of a single release readiness check."""

    name: str
    status: CheckStatus
    detail: str

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid check status {self.status!r}; expected one of {sorted(VALID_STATUSES)}"
            )

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class ReleaseReport:
    """Aggregated release readiness report across all checks."""

    ready: bool
    repo_root: str
    passed_count: int
    warn_count: int
    fail_count: int
    checks: list[CheckOutcome]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "repo_root": self.repo_root,
            "passed_count": self.passed_count,
            "warn_count": self.warn_count,
            "fail_count": self.fail_count,
            "checks": [check.to_dict() for check in self.checks],
        }


def _rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_repo_files(repo_root: Path) -> list[Path]:
    """Deterministically collect non-ignored files under repo_root."""
    if not repo_root.is_dir():
        return []

    collected: list[Path] = []
    stack: list[Path] = [repo_root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name in IGNORED_DIRS:
                    continue
                subdirs.append(entry)
            elif entry.is_file():
                collected.append(entry)
        # Push in reverse order so lexicographically smallest subdir pops first.
        stack.extend(reversed(subdirs))

    return sorted(collected, key=lambda p: _rel_posix(p, repo_root))


def _check_python_syntax(repo_root: Path) -> CheckOutcome:
    py_files: list[Path] = []
    for rel_dir in PYTHON_SOURCE_DIRS:
        base_dir = repo_root / rel_dir
        if not base_dir.is_dir():
            continue
        for candidate in sorted(base_dir.rglob("*.py")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if any(part in IGNORED_DIRS for part in candidate.relative_to(repo_root).parts):
                continue
            py_files.append(candidate)

    for rel_file in PYTHON_ROOT_FILES:
        candidate = repo_root / rel_file
        if candidate.is_file() and not candidate.is_symlink():
            py_files.append(candidate)

    py_files = sorted(set(py_files), key=lambda p: _rel_posix(p, repo_root))
    if not py_files:
        return CheckOutcome(
            name="python_syntax",
            status="warn",
            detail="No Python source files found in target directories.",
        )

    errors: list[str] = []
    for py_file in py_files:
        rel = _rel_posix(py_file, repo_root)
        try:
            source = py_file.read_text(encoding="utf-8")
            ast.parse(source, filename=rel)
        except SyntaxError as exc:
            line_info = f":{exc.lineno}" if exc.lineno is not None else ""
            errors.append(f"{rel}{line_info} ({exc.msg})")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel} ({exc})")

    if errors:
        return CheckOutcome(
            name="python_syntax",
            status="fail",
            detail=f"Syntax errors in {len(errors)} file(s): {', '.join(errors)}",
        )

    return CheckOutcome(
        name="python_syntax",
        status="pass",
        detail=f"Parsed {len(py_files)} Python file(s) with no syntax errors.",
    )


def _check_json_configs(repo_root: Path) -> CheckOutcome:
    config_dir = repo_root / "config"
    if not config_dir.is_dir():
        return CheckOutcome(
            name="json_configs",
            status="warn",
            detail="config/ directory not found.",
        )

    json_files = sorted(
        (
            p
            for p in config_dir.rglob("*.json")
            if p.is_file() and not p.is_symlink()
        ),
        key=lambda p: _rel_posix(p, repo_root),
    )
    if not json_files:
        return CheckOutcome(
            name="json_configs",
            status="warn",
            detail="No JSON configuration files found under config/.",
        )

    errors: list[str] = []
    for json_file in json_files:
        rel = _rel_posix(json_file, repo_root)
        try:
            text = json_file.read_text(encoding="utf-8")
            json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"{rel}:{exc.lineno}:{exc.colno} ({exc.msg})")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel} ({exc})")

    if errors:
        return CheckOutcome(
            name="json_configs",
            status="fail",
            detail=f"Invalid JSON in {len(errors)} file(s): {', '.join(errors)}",
        )

    return CheckOutcome(
        name="json_configs",
        status="pass",
        detail=f"Validated {len(json_files)} JSON config file(s) under config/.",
    )


def _is_committed_env_file(path: Path) -> bool:
    name = path.name
    if name.lower().endswith(".example"):
        return False
    return name == ".env" or name.startswith(".env.")


def _check_no_secrets_in_repo(repo_root: Path) -> CheckOutcome:
    files = _iter_repo_files(repo_root)
    env_violations: list[str] = []
    key_violations: list[str] = []
    scanned_count = 0

    for file_path in files:
        rel = _rel_posix(file_path, repo_root)
        if _is_committed_env_file(file_path):
            env_violations.append(rel)

        if file_path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            if file_path.stat().st_size > MAX_SECRET_SCAN_BYTES:
                continue
            raw = file_path.read_bytes()
        except OSError:
            continue

        if b"\x00" in raw:
            continue

        scanned_count += 1
        text = raw.decode("utf-8", errors="ignore")
        if PRIVATE_KEY_PATTERN.search(text):
            key_violations.append(rel)

    findings: list[str] = []
    if env_violations:
        findings.append(f"committed .env file(s): {', '.join(env_violations)}")
    if key_violations:
        findings.append(f"private key material in: {', '.join(key_violations)}")

    if findings:
        return CheckOutcome(
            name="no_secrets_in_repo",
            status="fail",
            detail="Secrets detected: " + "; ".join(findings),
        )

    return CheckOutcome(
        name="no_secrets_in_repo",
        status="pass",
        detail=f"Scanned {scanned_count} text file(s); no private keys or committed .env files found.",
    )


def _check_required_files(repo_root: Path) -> CheckOutcome:
    missing: list[str] = []
    for rel_path in REQUIRED_EXACT_FILES:
        if not (repo_root / rel_path).is_file():
            missing.append(rel_path)

    if not any((repo_root / rel_path).is_file() for rel_path in REQUIRED_ANY_REQUIREMENTS):
        missing.append(" or ".join(REQUIRED_ANY_REQUIREMENTS))

    if missing:
        return CheckOutcome(
            name="required_files",
            status="fail",
            detail=f"Missing required deliverable(s): {', '.join(missing)}",
        )

    return CheckOutcome(
        name="required_files",
        status="pass",
        detail="All core repository deliverables are present.",
    )


def _check_no_external_cdns(repo_root: Path) -> CheckOutcome:
    templates_dir = repo_root / "dashboard" / "templates"
    if not templates_dir.is_dir():
        return CheckOutcome(
            name="no_external_cdns",
            status="warn",
            detail="dashboard/templates/ directory not found.",
        )

    template_files = sorted(
        (
            p
            for p in templates_dir.rglob("*")
            if p.is_file() and not p.is_symlink()
        ),
        key=lambda p: _rel_posix(p, repo_root),
    )
    if not template_files:
        return CheckOutcome(
            name="no_external_cdns",
            status="warn",
            detail="No template files found under dashboard/templates/.",
        )

    violations: list[str] = []
    for template_path in template_files:
        rel = _rel_posix(template_path, repo_root)
        try:
            content = template_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            violations.append(f"{rel} (unreadable: {exc})")
            continue
        matches = sorted({m.group(0).lower() for m in EXTERNAL_CDN_PATTERN.finditer(content)})
        if matches:
            violations.append(f"{rel} ({', '.join(matches)})")

    if violations:
        return CheckOutcome(
            name="no_external_cdns",
            status="fail",
            detail=f"External CDN URL(s) detected in: {'; '.join(violations)}",
        )

    return CheckOutcome(
        name="no_external_cdns",
        status="pass",
        detail=f"Checked {len(template_files)} template(s); no external CDN URLs found.",
    )


def verify_release(repo_root: Path, *, strict: bool = False) -> ReleaseReport:
    """Run all release readiness gates against repo_root."""
    resolved_root = Path(repo_root).resolve()
    checks = [
        _check_python_syntax(resolved_root),
        _check_json_configs(resolved_root),
        _check_no_secrets_in_repo(resolved_root),
        _check_required_files(resolved_root),
        _check_no_external_cdns(resolved_root),
    ]
    passed_count = sum(1 for check in checks if check.status == "pass")
    warn_count = sum(1 for check in checks if check.status == "warn")
    fail_count = sum(1 for check in checks if check.status == "fail")
    ready = fail_count == 0 and (not strict or warn_count == 0)

    return ReleaseReport(
        ready=ready,
        repo_root=str(resolved_root),
        passed_count=passed_count,
        warn_count=warn_count,
        fail_count=fail_count,
        checks=checks,
    )


def _format_text_report(report: ReleaseReport) -> str:
    lines = [f"Release verification for: {report.repo_root}"]
    for check in report.checks:
        tag = check.status.upper()
        lines.append(f"  [{tag}] {check.name}: {check.detail}")
    verdict = "READY" if report.ready else "NOT READY"
    lines.append(
        f"Summary: {verdict} "
        f"(pass={report.passed_count}, warn={report.warn_count}, fail={report.fail_count})"
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Verify full-stack release readiness using read-only checks."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=default_root,
        help=f"Path to repository root (default: {default_root}).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as failures.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit the verification report as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    report = verify_release(args.repo_root, strict=args.strict)
    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(_format_text_report(report))
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
