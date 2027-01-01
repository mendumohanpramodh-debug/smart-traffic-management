"""Stdlib-only Python dependency pinning and requirements hygiene checker.

Usage:
    python scripts/pin_dependencies.py
    python scripts/pin_dependencies.py --check
    python scripts/pin_dependencies.py --strict-exact --json requirements.txt
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

_IGNORED_LONG_OPTIONS = frozenset(
    {
        "--requirement",
        "--constraint",
        "--find-links",
        "--extra-index-url",
        "--index-url",
        "--trusted-host",
        "--pre",
        "--no-index",
        "--no-binary",
        "--only-binary",
        "--prefer-binary",
        "--require-hashes",
        "--use-feature",
        "--no-deps",
    }
)
_IGNORED_SHORT_PREFIXES = ("-r", "-c", "-f", "-i")

_PEP503_RE = re.compile(r"[-_.]+")
_DIRECT_URL_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*@\s*(?P<url>.+)$"
)
_REQ_SPEC_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?P<spec>.*)$"
)
_EXACT_PIN_RE = re.compile(r"^==\s*[^,\s*]+$")
_RANGE_OP_RE = re.compile(r"(?:>=|~=|<=|<|>|==\s*[^,\s]*\*)")
_EGG_FRAGMENT_RE = re.compile(r"#egg=([A-Za-z0-9][A-Za-z0-9._-]*)")
_HTTP_URL_RE = re.compile(r"(?:^|[\s@+])http://", re.IGNORECASE)
_HASH_OPTION_RE = re.compile(r"\s+--hash=\S+")


def normalize_package_name(name: str) -> str:
    """Normalize a Python package name according to PEP 503."""
    return _PEP503_RE.sub("-", name).lower()


@dataclass(frozen=True)
class RequirementEntry:
    """A single parsed requirement entry from a requirements file."""

    file: str
    line_number: int
    raw: str
    name: str
    specifier: str
    is_pinned: bool
    is_ranged: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _is_ignored_option_line(stripped: str) -> bool:
    """Return True if a line is a pip option directive that should be ignored."""
    if stripped.startswith(("-e ", "-e=", "--editable ", "--editable=")):
        return False
    if stripped.startswith(_IGNORED_SHORT_PREFIXES):
        return True
    first_token = stripped.split(None, 1)[0].split("=", 1)[0]
    if first_token in _IGNORED_LONG_OPTIONS:
        return True
    return stripped.startswith("--")


def _strip_inline_comment(line: str) -> str:
    """Strip inline `#` comments while preserving URL fragments like `#egg=`."""
    if "://" in line:
        return re.sub(r"\s+#.*$", "", line).strip()
    return line.split("#", 1)[0].strip()


def _classify_specifier(specifier: str) -> tuple[bool, bool]:
    """Classify a version specifier as (is_pinned, is_ranged)."""
    spec = specifier.strip()
    if not spec:
        return False, False
    if _EXACT_PIN_RE.fullmatch(spec):
        return True, False
    if _RANGE_OP_RE.search(spec):
        return False, True
    return False, False


def _parse_url_entry(
    file_str: str,
    line_number: int,
    raw: str,
    cleaned: str,
) -> RequirementEntry:
    """Parse a bare or editable VCS/HTTP URL requirement line."""
    url_part = cleaned
    if url_part.startswith("--editable="):
        url_part = url_part[len("--editable=") :].strip()
    elif url_part.startswith("--editable "):
        url_part = url_part[len("--editable ") :].strip()
    elif url_part.startswith("-e="):
        url_part = url_part[len("-e=") :].strip()
    elif url_part.startswith("-e "):
        url_part = url_part[len("-e ") :].strip()

    egg_match = _EGG_FRAGMENT_RE.search(url_part)
    if egg_match:
        name = normalize_package_name(egg_match.group(1))
    else:
        name = url_part

    return RequirementEntry(
        file=file_str,
        line_number=line_number,
        raw=raw,
        name=name,
        specifier=url_part,
        is_pinned=False,
        is_ranged=False,
    )


def parse_requirements_file(path: Path) -> list[RequirementEntry]:
    """Parse a pip requirements file into normalized RequirementEntry records."""
    entries: list[RequirementEntry] = []
    file_str = str(path)
    content = path.read_text(encoding="utf-8")

    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _is_ignored_option_line(stripped):
            continue

        cleaned = _strip_inline_comment(stripped)
        if not cleaned:
            continue

        # Strip environment markers (`; ...`) and `--hash=...` options.
        cleaned = cleaned.split(";", 1)[0].strip()
        cleaned = _HASH_OPTION_RE.sub("", cleaned).strip()
        if not cleaned:
            continue

        direct_match = _DIRECT_URL_RE.match(cleaned)
        if direct_match:
            name = normalize_package_name(direct_match.group("name"))
            url = direct_match.group("url").strip()
            entries.append(
                RequirementEntry(
                    file=file_str,
                    line_number=line_number,
                    raw=stripped,
                    name=name,
                    specifier=f"@ {url}",
                    is_pinned=False,
                    is_ranged=False,
                )
            )
            continue

        if "://" in cleaned or cleaned.startswith(("-e ", "-e=", "--editable ", "--editable=")):
            entries.append(_parse_url_entry(file_str, line_number, stripped, cleaned))
            continue

        req_match = _REQ_SPEC_RE.match(cleaned)
        if not req_match:
            continue

        name = normalize_package_name(req_match.group("name"))
        specifier = req_match.group("spec").strip()
        is_pinned, is_ranged = _classify_specifier(specifier)
        entries.append(
            RequirementEntry(
                file=file_str,
                line_number=line_number,
                raw=stripped,
                name=name,
                specifier=specifier,
                is_pinned=is_pinned,
                is_ranged=is_ranged,
            )
        )

    return entries


def _is_unsafe_http_entry(entry: RequirementEntry) -> bool:
    """Return True if an entry references an insecure http:// URL."""
    return bool(
        _HTTP_URL_RE.search(entry.specifier)
        or _HTTP_URL_RE.search(entry.raw)
        or entry.specifier.lower().startswith("http://")
        or entry.raw.lower().startswith("http://")
    )


def audit_requirements(
    files: list[Path],
    *,
    require_exact_pins: bool = False,
) -> dict[str, Any]:
    """Audit requirements files for unpinned packages, duplicates, and unsafe URLs."""
    issues: list[dict[str, Any]] = []
    total_entries = 0

    for file_path in files:
        entries = parse_requirements_file(file_path)
        total_entries += len(entries)
        seen_in_file: dict[str, int] = {}

        for entry in entries:
            if entry.name in seen_in_file:
                issues.append(
                    {
                        "file": entry.file,
                        "line_number": entry.line_number,
                        "package": entry.name,
                        "code": "duplicate",
                        "message": (
                            f"Duplicate package '{entry.name}' "
                            f"(first declared on line {seen_in_file[entry.name]})."
                        ),
                        "raw": entry.raw,
                    }
                )
            else:
                seen_in_file[entry.name] = entry.line_number

            is_unsafe_url = _is_unsafe_http_entry(entry)
            if is_unsafe_url:
                issues.append(
                    {
                        "file": entry.file,
                        "line_number": entry.line_number,
                        "package": entry.name,
                        "code": "unsafe_url",
                        "message": f"Insecure HTTP URL in requirement '{entry.raw}'.",
                        "raw": entry.raw,
                    }
                )

            is_url_ref = "://" in entry.specifier or "://" in entry.raw
            if not entry.is_pinned and not entry.is_ranged and not is_url_ref:
                issues.append(
                    {
                        "file": entry.file,
                        "line_number": entry.line_number,
                        "package": entry.name,
                        "code": "unpinned",
                        "message": f"Package '{entry.name}' has no version specifier.",
                        "raw": entry.raw,
                    }
                )
            elif require_exact_pins and not entry.is_pinned:
                issues.append(
                    {
                        "file": entry.file,
                        "line_number": entry.line_number,
                        "package": entry.name,
                        "code": "not_exact_pin",
                        "message": (
                            f"Package '{entry.name}' does not use an exact '==' pin "
                            f"(found '{entry.specifier or entry.raw}')."
                        ),
                        "raw": entry.raw,
                    }
                )

    return {
        "files": [str(p) for p in files],
        "total_entries": total_entries,
        "issues": issues,
        "passed": len(issues) == 0,
    }


def discover_default_files(root: Path = REPO_ROOT) -> list[Path]:
    """Return sorted existing `requirements*.txt` files in the repository root."""
    return sorted(p for p in root.glob("requirements*.txt") if p.is_file())


def _format_human_report(report: dict[str, Any]) -> str:
    """Format an audit report for terminal output."""
    lines = [
        f"Audited {len(report['files'])} file(s), {report['total_entries']} requirement(s).",
    ]
    if report["passed"]:
        lines.append("PASS: No dependency hygiene issues found.")
    else:
        lines.append(f"FAIL: Found {len(report['issues'])} issue(s):")
        for issue in report["issues"]:
            lines.append(
                f"  - {issue['file']}:{issue['line_number']} "
                f"[{issue['code']}] {issue['message']}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Check Python requirements files for pinning and dependency hygiene."
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Requirement files to audit (defaults to requirements*.txt in repo root).",
    )
    parser.add_argument(
        "--strict-exact",
        action="store_true",
        help="Require exact '==' version pins for every requirement.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the audit report as JSON.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit with code 1 if any issues are found.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    target_files: list[Path] = list(args.files) if args.files else discover_default_files()
    missing = [p for p in target_files if not p.is_file()]
    if missing:
        for path in missing:
            print(f"error: requirements file not found: {path}", file=sys.stderr)
        return 1

    report = audit_requirements(target_files, require_exact_pins=args.strict_exact)

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human_report(report))

    if args.check and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
