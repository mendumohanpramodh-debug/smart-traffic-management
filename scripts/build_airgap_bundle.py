"""Build a reproducible offline air-gapped deployment bundle (.tar.gz).

Collects repository source code, configuration, deployment manifests, and
requirements into a deterministic ``.tar.gz`` archive containing an embedded
``BUNDLE_MANIFEST.json`` and ``SHA256SUMS`` file, while strictly excluding
sensitive and transient paths.

Examples:
    python3 scripts/build_airgap_bundle.py --output /tmp/smart-traffic-bundle.tar.gz
    python3 scripts/build_airgap_bundle.py --dry-run --json
    python3 scripts/build_airgap_bundle.py --source-dir /path/to/repo --output bundle.tar.gz --json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        "venv",
        ".venv",
        "node_modules",
    }
)

EXCLUDED_SUFFIXES = (".pyc", ".db", ".pem", ".key")

GENERATED_ROOT_FILES = frozenset({"BUNDLE_MANIFEST.json", "SHA256SUMS"})

_CHUNK_SIZE = 1024 * 1024


def _normalize_parts(rel_path: str | os.PathLike[str]) -> tuple[str, ...]:
    raw = str(rel_path).replace("\\", "/")
    return tuple(part for part in raw.split("/") if part and part != ".")


def should_exclude(rel_path: str | os.PathLike[str]) -> bool:
    """Return True if *rel_path* matches a sensitive or transient exclusion rule."""
    parts = _normalize_parts(rel_path)
    if not parts:
        return False

    for part in parts:
        if part in EXCLUDED_DIRS:
            return True

    name = parts[-1]
    name_lower = name.lower()

    if name_lower == ".env":
        return True
    if name_lower.startswith(".env.") and not name_lower.endswith(".example"):
        return True

    if name_lower.endswith(EXCLUDED_SUFFIXES):
        return True

    # Exclude *.sqlite and *.sqlite* extensions (e.g. .sqlite, .sqlite3, .sqlite-wal)
    dot_segments = name_lower.split(".")[1:]
    if any(seg.startswith("sqlite") for seg in dot_segments):
        return True

    return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def collect_bundle_entries(source_dir: str | os.PathLike[str]) -> list[tuple[str, Path]]:
    """Walk *source_dir* and return sorted ``(rel_posix_path, abs_path)`` entries."""
    source_root = Path(source_dir).resolve()
    if not source_root.exists():
        raise FileNotFoundError(f"Source directory does not exist: {source_root}")
    if not source_root.is_dir():
        raise NotADirectoryError(f"Source path is not a directory: {source_root}")

    entries: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(source_root, followlinks=False):
        current_dir = Path(dirpath)
        rel_dir = current_dir.relative_to(source_root)

        # Prune excluded directories in-place so os.walk does not descend into them.
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            candidate_rel = (rel_dir / dirname).as_posix() if rel_dir != Path(".") else dirname
            if not should_exclude(candidate_rel):
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            full_path = current_dir / filename
            if full_path.is_symlink() or not full_path.is_file():
                continue
            rel_posix = full_path.relative_to(source_root).as_posix()
            if rel_posix in GENERATED_ROOT_FILES:
                continue
            if should_exclude(rel_posix):
                continue
            entries.append((rel_posix, full_path))

    entries.sort(key=lambda item: item[0])
    return entries


def _normalized_tarinfo(name: str, size: int, *, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.size = size
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mode = mode
    return info


def build_bundle(
    source_dir: str | os.PathLike[str],
    output_path: str | os.PathLike[str] | None,
    *,
    dry_run: bool = False,
) -> dict[str, object]:
    """Build an air-gapped ``.tar.gz`` deployment bundle from *source_dir*.

    When *dry_run* is True, computes the full file list and checksums without
    writing an archive to disk.
    """
    if not dry_run and output_path is None:
        raise ValueError("output_path is required unless dry_run=True")

    source_root = Path(source_dir).resolve()
    resolved_output = Path(output_path).resolve() if output_path is not None else None

    entries = collect_bundle_entries(source_root)
    if resolved_output is not None:
        entries = [(rel, full) for rel, full in entries if full.resolve() != resolved_output]

    manifest_files: list[dict[str, object]] = []
    sha256_lines: list[str] = []
    total_bytes = 0

    for rel_path, full_path in entries:
        size = full_path.stat().st_size
        digest = _sha256_file(full_path)
        total_bytes += size
        manifest_files.append(
            {
                "path": rel_path,
                "size": size,
                "sha256": digest,
            }
        )
        sha256_lines.append(f"{digest}  {rel_path}\n")

    manifest: dict[str, object] = {
        "schema_version": 1,
        "bundle_format": "tar.gz",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_dir": source_root.name,
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "sha256sums_file": "SHA256SUMS",
        "files": manifest_files,
    }

    result: dict[str, object] = {
        "dry_run": dry_run,
        "source_dir": str(source_root),
        "output": str(resolved_output) if resolved_output is not None else None,
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "files": manifest_files,
        "manifest": manifest,
    }

    if dry_run:
        return result

    assert resolved_output is not None
    resolved_output.parent.mkdir(parents=True, exist_ok=True)

    sha256sums_bytes = "".join(sha256_lines).encode("utf-8")
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    with tarfile.open(resolved_output, mode="w:gz") as archive:
        for rel_path, full_path in entries:
            stat_result = full_path.stat()
            mode = 0o755 if (stat_result.st_mode & 0o100) else 0o644
            tarinfo = _normalized_tarinfo(rel_path, stat_result.st_size, mode=mode)
            with full_path.open("rb") as handle:
                archive.addfile(tarinfo, handle)

        sums_info = _normalized_tarinfo("SHA256SUMS", len(sha256sums_bytes), mode=0o644)
        archive.addfile(sums_info, io.BytesIO(sha256sums_bytes))

        manifest_info = _normalized_tarinfo(
            "BUNDLE_MANIFEST.json", len(manifest_bytes), mode=0o644
        )
        archive.addfile(manifest_info, io.BytesIO(manifest_bytes))

    result["bundle_sha256"] = _sha256_file(resolved_output)
    result["bundle_bytes"] = resolved_output.stat().st_size
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build a reproducible offline air-gapped deployment bundle (.tar.gz) "
            "with embedded BUNDLE_MANIFEST.json and SHA256SUMS."
        )
    )
    parser.add_argument(
        "--source-dir",
        default=str(REPO_ROOT),
        help="Repository root directory to package (default: repo root).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Destination .tar.gz bundle path (required unless --dry-run).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and hash bundle contents without writing an archive.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for building an offline air-gapped deployment bundle."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not args.dry_run and not args.output:
        parser.error("--output is required unless --dry-run is specified")

    try:
        summary = build_bundle(args.source_dir, args.output, dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        if args.dry_run:
            print(
                f"Dry run complete: {summary['file_count']} files "
                f"({summary['total_bytes']} bytes) from {summary['source_dir']}"
            )
        else:
            print(
                f"Created air-gap bundle: {summary['output']} "
                f"({summary['file_count']} files, {summary['bundle_bytes']} bytes compressed, "
                f"sha256={summary['bundle_sha256']})"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
