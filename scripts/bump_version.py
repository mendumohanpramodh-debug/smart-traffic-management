"""Stdlib-only Semantic Versioning (MAJOR.MINOR.PATCH[-prerelease]) bump CLI.

Examples:
    python3 scripts/bump_version.py --current 1.2.3 --part minor --dry-run --json
    python3 scripts/bump_version.py --version-file VERSION --part patch --write
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Sequence

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_PRERELEASE_RE = re.compile(r"^[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*$")
_VALID_PARTS = ("major", "minor", "patch")


def _validate_prerelease(prerelease: str) -> None:
    if not _PRERELEASE_RE.fullmatch(prerelease):
        raise ValueError(f"Invalid prerelease identifier: {prerelease!r}")
    for ident in prerelease.split("."):
        if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
            raise ValueError(
                f"Numeric prerelease identifier must not have leading zeros: {prerelease!r}"
            )


@dataclass(frozen=True)
class SemVer:
    """Immutable Semantic Version (`MAJOR.MINOR.PATCH[-prerelease]`)."""

    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("major", self.major),
            ("minor", self.minor),
            ("patch", self.patch),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
        if self.prerelease is not None:
            if not isinstance(self.prerelease, str) or not self.prerelease:
                raise ValueError(f"Invalid prerelease identifier: {self.prerelease!r}")
            _validate_prerelease(self.prerelease)

    @classmethod
    def parse(cls, text: str) -> SemVer:
        """Parse a `MAJOR.MINOR.PATCH[-prerelease]` version string."""
        if not isinstance(text, str):
            raise ValueError(f"Version must be a string, got {type(text).__name__}")
        cleaned = text.strip()
        match = _SEMVER_RE.fullmatch(cleaned)
        if not match:
            raise ValueError(
                f"Invalid semantic version {text!r}; expected MAJOR.MINOR.PATCH[-prerelease]"
            )
        major, minor, patch, prerelease = match.groups()
        return cls(int(major), int(minor), int(patch), prerelease)

    def bump(self, part: str) -> SemVer:
        """Return a new bumped SemVer with any prerelease suffix stripped."""
        if part == "major":
            return SemVer(self.major + 1, 0, 0, None)
        if part == "minor":
            return SemVer(self.major, self.minor + 1, 0, None)
        if part == "patch":
            return SemVer(self.major, self.minor, self.patch + 1, None)
        raise ValueError(
            f"Invalid bump part {part!r}; expected one of {', '.join(_VALID_PARTS)}"
        )

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease is not None else base


def plan_version_bump(current: str, part: str) -> dict[str, str]:
    """Compute the next semantic version and git tag without modifying disk."""
    previous = SemVer.parse(current)
    next_version = previous.bump(part)
    next_str = str(next_version)
    return {
        "previous": str(previous),
        "next": next_str,
        "part": part,
        "tag": f"v{next_str}",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan or apply a Semantic Versioning (MAJOR.MINOR.PATCH) bump."
    )
    parser.add_argument(
        "--current",
        help="Current semantic version string (e.g. 1.2.3 or 1.2.3-rc.1).",
    )
    parser.add_argument(
        "--version-file",
        type=Path,
        help="Path to a version file to read from (when --current is omitted) and optionally write.",
    )
    parser.add_argument(
        "--part",
        choices=_VALID_PARTS,
        default="patch",
        help="Version component to increment (default: patch).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned version bump without writing to any file.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the bumped version to --version-file (ignored if --dry-run or no --version-file).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the planned version bump as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.current is None and args.version_file is None:
        parser.error("either --current or --version-file must be provided")

    try:
        if args.current is not None:
            current_text = args.current
        else:
            current_text = args.version_file.read_text(encoding="utf-8").strip()

        plan = plan_version_bump(current_text, args.part)

        if args.write and args.version_file is not None and not args.dry_run:
            args.version_file.write_text(f"{plan['next']}\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"{plan['previous']} -> {plan['next']} ({plan['tag']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
