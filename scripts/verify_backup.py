#!/usr/bin/env python3
"""Automated SQLite online backup, integrity verification, and rotation CLI.

Examples:
    python scripts/verify_backup.py --db data/traffic.db --output-dir data/backups
    python scripts/verify_backup.py --db data/traffic.db --output-dir /var/backups/smart-traffic --keep 7 --json
    python scripts/verify_backup.py --verify-existing /var/backups/smart-traffic/traffic-20261224T150000000000Z.db --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_BACKUP_PREFIX = "traffic"
DEFAULT_KEEP = 7
DEFAULT_TIMEOUT = 30.0
SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"


def _default_db_path() -> Path:
    """Resolve the configured SQLite database path, falling back to data/traffic.db."""
    try:
        from core.config import load_config, project_path

        config = load_config()
        return project_path(config["database"]["path"])
    except Exception:
        return ROOT / "data" / "traffic.db"


def sidecar_path_for(backup_path: Path) -> Path:
    """Return the .sha256 sidecar path corresponding to a backup file."""
    return Path(f"{backup_path}.sha256")


def compute_sha256(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_sha256_sidecar(backup_path: Path, digest: str | None = None) -> tuple[Path, str]:
    """Write a GNU sha256sum-compatible sidecar file atomically."""
    actual = digest or compute_sha256(backup_path)
    sidecar = sidecar_path_for(backup_path)
    line = f"{actual}  {backup_path.name}\n"

    fd, tmp_name = tempfile.mkstemp(dir=sidecar.parent, prefix=f".{sidecar.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(sidecar)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return sidecar, actual


def read_sha256_sidecar(sidecar_path: Path) -> str:
    """Parse the expected SHA-256 hex digest from a .sha256 sidecar file."""
    content = sidecar_path.read_text(encoding="utf-8").strip()
    if not content:
        raise ValueError(f"Checksum sidecar file is empty: {sidecar_path}")
    first_line = content.splitlines()[0].strip()
    token = first_line.split()[0].lower()
    if len(token) != 64 or any(ch not in "0123456789abcdef" for ch in token):
        raise ValueError(f"Invalid SHA-256 digest in sidecar {sidecar_path}: {token!r}")
    return token


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def get_table_row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Return a sorted mapping of user table name -> row count."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    counts: dict[str, int] = {}
    for (table_name,) in rows:
        count = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table_name)}").fetchone()[0]
        counts[str(table_name)] = int(count)
    return counts


def check_integrity(db_path: Path, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, list[str]]:
    """Run PRAGMA integrity_check on a SQLite file and return (ok, messages)."""
    if not db_path.is_file():
        return False, [f"Database file does not exist: {db_path}"]
    size = db_path.stat().st_size
    if size == 0:
        return False, [f"Database file is empty: {db_path}"]

    with db_path.open("rb") as handle:
        header = handle.read(len(SQLITE_HEADER_MAGIC))
    if header != SQLITE_HEADER_MAGIC:
        return False, [f"Invalid SQLite file header in {db_path}"]

    try:
        with closing(sqlite3.connect(str(db_path), timeout=timeout)) as conn:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as exc:
        return False, [f"SQLite error: {exc}"]

    messages = [str(row[0]) for row in rows]
    return messages == ["ok"], messages


def compare_row_counts(
    source_counts: dict[str, int],
    backup_counts: dict[str, int],
) -> tuple[bool, dict[str, dict[str, int | None]]]:
    """Compare source and backup table row counts, returning (matched, mismatches)."""
    all_tables = sorted(set(source_counts) | set(backup_counts))
    mismatches: dict[str, dict[str, int | None]] = {}
    for table in all_tables:
        src_val = source_counts.get(table)
        bak_val = backup_counts.get(table)
        if src_val != bak_val:
            mismatches[table] = {"source": src_val, "backup": bak_val}
    return not mismatches, mismatches


def rotate_backups(output_dir: Path, prefix: str, keep: int) -> list[str]:
    """Delete old backup files (and their .sha256 sidecars) beyond the newest `keep`."""
    if keep < 1:
        raise ValueError("--keep must be >= 1")
    pattern = f"{prefix}-*.db"
    candidates = [p for p in output_dir.glob(pattern) if p.is_file()]
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)

    removed: list[str] = []
    for stale in candidates[keep:]:
        stale.unlink(missing_ok=True)
        sidecar_path_for(stale).unlink(missing_ok=True)
        removed.append(stale.name)
    return removed


def _next_backup_path(output_dir: Path, prefix: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = output_dir / f"{prefix}-{stamp}.db"
    counter = 1
    while candidate.exists():
        candidate = output_dir / f"{prefix}-{stamp}-{counter}.db"
        counter += 1
    return candidate


def verify_existing_backup(
    backup_path: Path,
    *,
    source_db: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Verify integrity, optional .sha256 sidecar, and optional source row counts."""
    backup_path = backup_path.resolve()
    result: dict[str, Any] = {
        "mode": "verify_existing",
        "ok": False,
        "backup_path": str(backup_path),
        "integrity_ok": False,
        "integrity_messages": [],
        "sha256": None,
        "sidecar_path": str(sidecar_path_for(backup_path)),
        "sidecar_present": False,
        "checksum_ok": None,
        "table_counts": {},
        "row_counts_match": None,
        "row_count_mismatches": {},
        "errors": [],
    }

    if not backup_path.is_file():
        result["errors"].append(f"Backup file not found: {backup_path}")
        return result

    integrity_ok, messages = check_integrity(backup_path, timeout=timeout)
    result["integrity_ok"] = integrity_ok
    result["integrity_messages"] = messages
    if not integrity_ok:
        result["errors"].append(f"Integrity check failed: {'; '.join(messages)}")

    actual_sha256 = compute_sha256(backup_path)
    result["sha256"] = actual_sha256

    sidecar = sidecar_path_for(backup_path)
    if sidecar.is_file():
        result["sidecar_present"] = True
        try:
            expected_sha256 = read_sha256_sidecar(sidecar)
            checksum_ok = actual_sha256 == expected_sha256
            result["checksum_ok"] = checksum_ok
            if not checksum_ok:
                result["errors"].append(
                    f"SHA-256 mismatch: expected {expected_sha256}, got {actual_sha256}"
                )
        except ValueError as exc:
            result["checksum_ok"] = False
            result["errors"].append(str(exc))

    if integrity_ok:
        try:
            with closing(sqlite3.connect(str(backup_path), timeout=timeout)) as bak_conn:
                bak_conn.execute("PRAGMA query_only = ON")
                backup_counts = get_table_row_counts(bak_conn)
            result["table_counts"] = backup_counts
        except sqlite3.DatabaseError as exc:
            result["errors"].append(f"Failed to read backup table counts: {exc}")
            return result

        if source_db is not None:
            source_db = source_db.resolve()
            if not source_db.is_file():
                result["row_counts_match"] = False
                result["errors"].append(f"Source database not found: {source_db}")
            else:
                try:
                    with closing(sqlite3.connect(str(source_db), timeout=timeout)) as src_conn:
                        src_conn.execute("PRAGMA query_only = ON")
                        source_counts = get_table_row_counts(src_conn)
                    matched, mismatches = compare_row_counts(source_counts, backup_counts)
                    result["row_counts_match"] = matched
                    result["row_count_mismatches"] = mismatches
                    if not matched:
                        result["errors"].append(
                            f"Row count mismatch against source DB: {mismatches}"
                        )
                except sqlite3.DatabaseError as exc:
                    result["row_counts_match"] = False
                    result["errors"].append(f"Failed to read source DB table counts: {exc}")

    result["ok"] = (
        result["integrity_ok"]
        and result["checksum_ok"] is not False
        and result["row_counts_match"] is not False
        and not result["errors"]
    )
    return result


def create_and_verify_backup(
    source_db: Path,
    output_dir: Path,
    *,
    prefix: str = DEFAULT_BACKUP_PREFIX,
    keep: int = DEFAULT_KEEP,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Perform an online SQLite backup, verify it, write .sha256, and rotate old backups."""
    if keep < 1:
        raise ValueError("--keep must be >= 1")

    source_db = source_db.resolve()
    output_dir = output_dir.resolve()
    result: dict[str, Any] = {
        "mode": "backup",
        "ok": False,
        "source_db": str(source_db),
        "backup_path": None,
        "sidecar_path": None,
        "sha256": None,
        "size_bytes": 0,
        "integrity_ok": False,
        "integrity_messages": [],
        "row_counts_match": False,
        "table_counts": {},
        "row_count_mismatches": {},
        "rotated_files": [],
        "kept": keep,
        "errors": [],
    }

    if not source_db.is_file():
        result["errors"].append(f"Source database not found: {source_db}")
        return result

    output_dir.mkdir(parents=True, exist_ok=True)
    dest_path = _next_backup_path(output_dir, prefix)
    fd, tmp_name = tempfile.mkstemp(dir=output_dir, prefix=f".{dest_path.name}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with closing(sqlite3.connect(str(source_db), timeout=timeout)) as src_conn:
            with closing(sqlite3.connect(str(tmp_path), timeout=timeout)) as dst_conn:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            source_counts = get_table_row_counts(src_conn)

        integrity_ok, messages = check_integrity(tmp_path, timeout=timeout)
        result["integrity_ok"] = integrity_ok
        result["integrity_messages"] = messages
        if not integrity_ok:
            result["errors"].append(f"Integrity check failed: {'; '.join(messages)}")
            tmp_path.unlink(missing_ok=True)
            return result

        with closing(sqlite3.connect(str(tmp_path), timeout=timeout)) as bak_conn:
            bak_conn.execute("PRAGMA query_only = ON")
            backup_counts = get_table_row_counts(bak_conn)

        matched, mismatches = compare_row_counts(source_counts, backup_counts)
        result["table_counts"] = backup_counts
        result["row_counts_match"] = matched
        result["row_count_mismatches"] = mismatches
        if not matched:
            result["errors"].append(f"Row count mismatch between source and backup: {mismatches}")
            tmp_path.unlink(missing_ok=True)
            return result

        tmp_path.replace(dest_path)
        sidecar_path, digest = write_sha256_sidecar(dest_path)
        removed = rotate_backups(output_dir, prefix=prefix, keep=keep)

        result.update(
            {
                "ok": True,
                "backup_path": str(dest_path),
                "sidecar_path": str(sidecar_path),
                "sha256": digest,
                "size_bytes": dest_path.stat().st_size,
                "rotated_files": removed,
            }
        )
        return result
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        result["errors"].append(str(exc))
        return result


def _format_human(result: dict[str, Any]) -> str:
    status = "OK" if result["ok"] else "FAILED"
    lines = [f"[{status}] mode={result['mode']} backup={result.get('backup_path')}"]
    if result.get("sha256"):
        lines.append(f"  sha256: {result['sha256']}")
    lines.append(f"  integrity_check: {'ok' if result.get('integrity_ok') else 'failed'}")
    if result.get("row_counts_match") is not None:
        lines.append(
            f"  row_counts_match: {result['row_counts_match']} "
            f"({len(result.get('table_counts', {}))} tables)"
        )
    if result.get("rotated_files"):
        lines.append(f"  rotated: {', '.join(result['rotated_files'])}")
    for err in result.get("errors", []):
        lines.append(f"  error: {err}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Online SQLite backup, integrity verification, SHA-256 sidecar, and rotation CLI."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to the source SQLite database (defaults to configured database.path).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "data" / "backups",
        help="Directory where verified backup files and .sha256 sidecars are stored.",
    )
    parser.add_argument(
        "--prefix",
        default=DEFAULT_BACKUP_PREFIX,
        help=f"Filename prefix for backup files (default: {DEFAULT_BACKUP_PREFIX}).",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"Number of newest backups to keep during rotation (default: {DEFAULT_KEEP}).",
    )
    parser.add_argument(
        "--verify-existing",
        type=Path,
        default=None,
        metavar="BACKUP_DB",
        help="Verify an existing backup file instead of creating a new backup.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"SQLite busy timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.keep < 1:
        parser.error("--keep must be >= 1")

    if args.verify_existing is not None:
        result = verify_existing_backup(
            args.verify_existing,
            source_db=args.db,
            timeout=args.timeout,
        )
    else:
        source_db = args.db if args.db is not None else _default_db_path()
        result = create_and_verify_backup(
            source_db,
            args.output_dir,
            prefix=args.prefix,
            keep=args.keep,
            timeout=args.timeout,
        )

    if args.as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        stream = sys.stdout if result["ok"] else sys.stderr
        print(_format_human(result), file=stream)

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
