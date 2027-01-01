"""Edge device preflight readiness checker CLI.

Runs read-only, stdlib-only checks before starting the traffic management
pipeline on edge hardware:

    python scripts/edge_preflight.py
    python scripts/edge_preflight.py --data-dir data --config config/system_config.json
    python scripts/edge_preflight.py --min-disk-mb 1024 --strict --json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

CheckStatus = Literal["pass", "warn", "fail"]

MIN_PYTHON_VERSION = (3, 10)
DEFAULT_MIN_DISK_MB = 512
RECOMMENDED_CPU_CORES = 2
BYTES_PER_MB = 1024 * 1024


@dataclass(frozen=True)
class PreflightCheck:
    """Result of a single preflight check."""

    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    """Aggregated preflight readiness report."""

    ready: bool
    strict: bool
    platform: dict[str, str]
    checks: list[PreflightCheck]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "strict": self.strict,
            "platform": dict(self.platform),
            "checks": [asdict(check) for check in self.checks],
        }


def _nearest_existing_path(path: Path) -> Path | None:
    """Return ``path`` if it exists, otherwise its nearest existing ancestor."""
    resolved = path.expanduser().resolve()
    if resolved.exists():
        return resolved
    for parent in resolved.parents:
        if parent.exists():
            return parent
    return None


def check_python_version(version_info: tuple[int, ...] | None = None) -> PreflightCheck:
    """Verify the Python runtime meets the minimum supported version (>= 3.10)."""
    info = tuple(sys.version_info[:3]) if version_info is None else tuple(version_info)
    major = info[0] if len(info) > 0 else 0
    minor = info[1] if len(info) > 1 else 0
    micro = info[2] if len(info) > 2 else 0
    version_str = f"{major}.{minor}.{micro}"
    req_str = f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
    if (major, minor) >= MIN_PYTHON_VERSION:
        return PreflightCheck(
            name="python_version",
            status="pass",
            detail=f"Python {version_str} meets minimum requirement (>= {req_str})",
        )
    return PreflightCheck(
        name="python_version",
        status="fail",
        detail=f"Python {version_str} is below minimum requirement (>= {req_str})",
    )


def check_disk_space(data_dir: str | Path, min_disk_mb: int = DEFAULT_MIN_DISK_MB) -> PreflightCheck:
    """Verify available disk space at ``data_dir`` (or nearest existing parent)."""
    if min_disk_mb < 0:
        return PreflightCheck(
            name="disk_space",
            status="fail",
            detail=f"Invalid --min-disk-mb threshold ({min_disk_mb}); must be >= 0",
        )

    probe_path = _nearest_existing_path(Path(data_dir))
    if probe_path is None:
        return PreflightCheck(
            name="disk_space",
            status="fail",
            detail=f"Could not find an existing path to check disk space for {data_dir}",
        )

    try:
        usage = shutil.disk_usage(probe_path)
    except OSError as exc:
        return PreflightCheck(
            name="disk_space",
            status="fail",
            detail=f"Unable to query disk usage for {probe_path}: {exc}",
        )

    free_mb = usage.free / BYTES_PER_MB
    if free_mb >= min_disk_mb:
        return PreflightCheck(
            name="disk_space",
            status="pass",
            detail=f"{free_mb:.1f} MB free at {probe_path} (required >= {min_disk_mb} MB)",
        )
    return PreflightCheck(
        name="disk_space",
        status="fail",
        detail=f"Only {free_mb:.1f} MB free at {probe_path} (required >= {min_disk_mb} MB)",
    )


def check_data_dir_writable(data_dir: str | Path) -> PreflightCheck:
    """Verify ``data_dir`` or its nearest existing parent is writable without mutating files."""
    resolved = Path(data_dir).expanduser().resolve()
    if resolved.exists():
        if not resolved.is_dir():
            return PreflightCheck(
                name="data_dir_writable",
                status="fail",
                detail=f"{resolved} exists and is not a directory",
            )
        if os.access(resolved, os.W_OK | os.X_OK):
            return PreflightCheck(
                name="data_dir_writable",
                status="pass",
                detail=f"Data directory is writable: {resolved}",
            )
        return PreflightCheck(
            name="data_dir_writable",
            status="fail",
            detail=f"Data directory is not writable: {resolved}",
        )

    ancestor = _nearest_existing_path(resolved)
    if ancestor is None:
        return PreflightCheck(
            name="data_dir_writable",
            status="fail",
            detail=f"No existing parent directory found for {resolved}",
        )
    if not ancestor.is_dir():
        return PreflightCheck(
            name="data_dir_writable",
            status="fail",
            detail=f"Nearest existing ancestor is not a directory: {ancestor}",
        )
    if os.access(ancestor, os.W_OK | os.X_OK):
        return PreflightCheck(
            name="data_dir_writable",
            status="pass",
            detail=f"{resolved} does not exist yet; nearest existing parent is writable: {ancestor}",
        )
    return PreflightCheck(
        name="data_dir_writable",
        status="fail",
        detail=f"{resolved} does not exist yet; nearest existing parent is not writable: {ancestor}",
    )


def check_cpu_cores(cpu_count: int | None = None) -> PreflightCheck:
    """Check available logical CPU cores; warn if fewer than 2 cores are available."""
    cores = os.cpu_count() if cpu_count is None else cpu_count
    if cores is None or cores < 1:
        return PreflightCheck(
            name="cpu_cores",
            status="warn",
            detail=f"Unable to determine CPU core count (recommended >= {RECOMMENDED_CPU_CORES})",
        )
    if cores < RECOMMENDED_CPU_CORES:
        return PreflightCheck(
            name="cpu_cores",
            status="warn",
            detail=f"{cores} CPU core detected (recommended >= {RECOMMENDED_CPU_CORES})",
        )
    return PreflightCheck(
        name="cpu_cores",
        status="pass",
        detail=f"{cores} CPU cores available (recommended >= {RECOMMENDED_CPU_CORES})",
    )


def check_config_readable(config_path: str | Path | None) -> PreflightCheck:
    """If ``config_path`` is supplied, verify that it exists and contains valid JSON."""
    if config_path is None:
        return PreflightCheck(
            name="config_readable",
            status="pass",
            detail="No --config path supplied; skipped",
        )

    path = Path(config_path).expanduser()
    if not path.exists():
        return PreflightCheck(
            name="config_readable",
            status="fail",
            detail=f"Config file does not exist: {path}",
        )
    if not path.is_file():
        return PreflightCheck(
            name="config_readable",
            status="fail",
            detail=f"Config path is not a file: {path}",
        )

    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return PreflightCheck(
            name="config_readable",
            status="fail",
            detail=f"Unable to read config file {path}: {exc}",
        )

    try:
        json.loads(raw)
    except json.JSONDecodeError as exc:
        return PreflightCheck(
            name="config_readable",
            status="fail",
            detail=f"Invalid JSON in config file {path}: {exc}",
        )

    return PreflightCheck(
        name="config_readable",
        status="pass",
        detail=f"Valid JSON config: {path}",
    )


def run_preflight(
    data_dir: str | Path = "data",
    config: str | Path | None = None,
    min_disk_mb: int = DEFAULT_MIN_DISK_MB,
    strict: bool = False,
) -> PreflightReport:
    """Execute all edge preflight checks and compute overall readiness."""
    checks = [
        check_python_version(),
        check_disk_space(data_dir, min_disk_mb=min_disk_mb),
        check_data_dir_writable(data_dir),
        check_cpu_cores(),
        check_config_readable(config),
    ]
    has_fail = any(check.status == "fail" for check in checks)
    has_warn = any(check.status == "warn" for check in checks)
    ready = (not has_fail) and (not strict or not has_warn)

    host_platform = {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
    }
    return PreflightReport(
        ready=ready,
        strict=strict,
        platform=host_platform,
        checks=checks,
    )


def format_report(report: PreflightReport) -> str:
    """Render a PreflightReport as a human-readable multi-line string."""
    plat = report.platform
    header = (
        f"Edge Preflight Check ({plat.get('system', 'unknown')} "
        f"{plat.get('machine', 'unknown')}, Python {plat.get('python_version', 'unknown')})"
    )
    lines = [header, "-" * len(header)]
    for check in report.checks:
        tag = check.status.upper()
        lines.append(f"[{tag:4s}] {check.name}: {check.detail}")
    mode_note = " (strict mode)" if report.strict else ""
    summary = "READY" if report.ready else "NOT READY"
    lines.append(f"Overall: {summary}{mode_note}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edge_preflight.py",
        description="Run read-only edge device preflight readiness checks.",
    )
    parser.add_argument(
        "--data-dir",
        default="data",
        help="Target data directory to check for disk space and writability (default: data).",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a JSON configuration file to validate.",
    )
    parser.add_argument(
        "--min-disk-mb",
        type=int,
        default=DEFAULT_MIN_DISK_MB,
        help=f"Minimum required free disk space in MB (default: {DEFAULT_MIN_DISK_MB}).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as failures (ready=False if any check warns).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output the preflight report as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning 0 when ready and 1 when not ready."""
    parser = build_parser()
    args = parser.parse_args(argv)

    report = run_preflight(
        data_dir=args.data_dir,
        config=args.config,
        min_disk_mb=args.min_disk_mb,
        strict=args.strict,
    )
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_report(report))
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
