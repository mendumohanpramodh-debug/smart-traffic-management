"""Production SQLite database maintenance CLI.

Operational subcommands for live WAL-mode traffic databases:

    python scripts/db_maintenance.py check [--json]
    python scripts/db_maintenance.py backup --output /backups/traffic.db
    python scripts/db_maintenance.py restore --input /backups/traffic.db --yes
    python scripts/db_maintenance.py prune --days 90 [--vacuum] [--dry-run]

Pass ``--db <path>`` (before or after the subcommand) to target a specific
SQLite file; otherwise the database path is resolved from
``config/system_config.json`` and ``TRAFFIC_DB_PATH``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_config, project_path

DEFAULT_TIMEOUT = 30.0
TELEMETRY_TABLES = ("lane_metrics", "violations", "signal_events")


class MaintenanceError(RuntimeError):
    """Raised when a database maintenance operation cannot safely complete."""


def _sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    """Return the WAL and SHM sidecar paths for a SQLite database file."""
    base = str(db_path)
    return Path(f"{base}-wal"), Path(f"{base}-shm")


def _cleanup_sidecars(db_path: Path) -> None:
    """Remove stale -wal and -shm sidecar files if present."""
    for sidecar in _sidecar_paths(db_path):
        sidecar.unlink(missing_ok=True)


def _quote_ident(name: str) -> str:
    """Safely double-quote a SQLite identifier."""
    return '"' + name.replace('"', '""') + '"'


def _file_sizes(db_path: Path) -> dict[str, int]:
    """Return sizes in bytes for the main DB file and its WAL/SHM sidecars."""
    wal_path, shm_path = _sidecar_paths(db_path)
    main_size = db_path.stat().st_size if db_path.is_file() else 0
    wal_size = wal_path.stat().st_size if wal_path.is_file() else 0
    shm_size = shm_path.stat().st_size if shm_path.is_file() else 0
    return {
        "size_bytes": main_size,
        "wal_size_bytes": wal_size,
        "shm_size_bytes": shm_size,
        "total_size_bytes": main_size + wal_size + shm_size,
    }


def _require_existing_file(path: Path, label: str = "database") -> None:
    if not path.exists():
        raise MaintenanceError(f"{label} file does not exist: {path}")
    if not path.is_file():
        raise MaintenanceError(f"{label} path is not a regular file: {path}")


def check_integrity(db_path: Path, *, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, list[str]]:
    """Run ``PRAGMA integrity_check`` on an existing SQLite file.

    Returns ``(ok, messages)``. Never creates a new database file.
    """
    _require_existing_file(db_path, "database")
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=timeout)) as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as exc:
        return False, [str(exc)]
    messages = [str(row[0]) for row in rows] if rows else ["empty integrity_check result"]
    ok = len(messages) == 1 and messages[0].lower() == "ok"
    return ok, messages


def check_database(db_path: Path, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Inspect database integrity, journal mode, table row counts, and file size."""
    _require_existing_file(db_path, "database")
    sizes = _file_sizes(db_path)
    ok, integrity_messages = check_integrity(db_path, timeout=timeout)

    journal_mode = "unknown"
    tables: dict[str, int] = {}
    if ok:
        try:
            with contextlib.closing(sqlite3.connect(str(db_path), timeout=timeout)) as conn:
                jm_row = conn.execute("PRAGMA journal_mode").fetchone()
                if jm_row:
                    journal_mode = str(jm_row[0]).lower()
                table_rows = conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name"
                ).fetchall()
                for (table_name,) in table_rows:
                    count_row = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table_name)}").fetchone()
                    tables[str(table_name)] = int(count_row[0]) if count_row else 0
        except sqlite3.DatabaseError as exc:
            ok = False
            integrity_messages = [str(exc)]

    return {
        "db_path": str(db_path),
        "ok": ok,
        "integrity_check": integrity_messages,
        "journal_mode": journal_mode,
        **sizes,
        "tables": tables,
        "total_rows": sum(tables.values()),
    }


def backup_database(
    db_path: Path,
    output_path: Path,
    *,
    pages: int = 256,
    sleep: float = 0.01,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Create a verified online backup using SQLite's ``Connection.backup()`` API."""
    _require_existing_file(db_path, "source database")
    if pages == 0:
        pages = -1
    if pages < -1:
        raise MaintenanceError("--pages must be -1 (all at once) or a positive integer")

    resolved_src = db_path.resolve()
    resolved_dst = output_path.resolve()
    if resolved_src == resolved_dst:
        raise MaintenanceError(f"backup output path must differ from source database: {output_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)

        with (
            contextlib.closing(sqlite3.connect(str(db_path), timeout=timeout)) as src_conn,
            contextlib.closing(sqlite3.connect(str(tmp_path), timeout=timeout)) as dst_conn,
        ):
            src_conn.backup(dst_conn, pages=pages, sleep=sleep)

        ok, messages = check_integrity(tmp_path, timeout=timeout)
        if not ok:
            raise MaintenanceError(f"backup failed PRAGMA integrity_check: {'; '.join(messages)}")

        _cleanup_sidecars(tmp_path)
        _cleanup_sidecars(output_path)
        tmp_path.replace(output_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            _cleanup_sidecars(tmp_path)
            tmp_path.unlink(missing_ok=True)

    return {
        "source": str(db_path),
        "output": str(output_path),
        "size_bytes": output_path.stat().st_size,
        "integrity_ok": True,
        "integrity_check": ["ok"],
    }


def restore_database(
    db_path: Path,
    input_path: Path,
    *,
    yes: bool,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Validate a backup file with ``PRAGMA integrity_check`` and restore it safely."""
    if not yes:
        raise MaintenanceError("refusing destructive restore without --yes confirmation")

    _require_existing_file(input_path, "backup input")

    resolved_in = input_path.resolve()
    resolved_target = db_path.resolve()
    if resolved_in == resolved_target:
        raise MaintenanceError(f"restore input path must differ from target database: {input_path}")

    ok, messages = check_integrity(input_path, timeout=timeout)
    if not ok:
        raise MaintenanceError(f"backup file failed PRAGMA integrity_check: {'; '.join(messages)}")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    staged_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=db_path.parent,
            prefix=f".{db_path.name}.restore.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            staged_path = Path(handle.name)

        # Stage via SQLite backup API so any WAL sidecars on the backup are folded
        # cleanly into a single self-contained database file before atomic swap.
        with (
            contextlib.closing(sqlite3.connect(str(input_path), timeout=timeout)) as src_conn,
            contextlib.closing(sqlite3.connect(str(staged_path), timeout=timeout)) as dst_conn,
        ):
            src_conn.backup(dst_conn)

        staged_ok, staged_messages = check_integrity(staged_path, timeout=timeout)
        if not staged_ok:
            raise MaintenanceError(f"staged restore failed PRAGMA integrity_check: {'; '.join(staged_messages)}")

        _cleanup_sidecars(staged_path)
        staged_path.replace(db_path)
        staged_path = None
        # Remove stale WAL/SHM sidecars from the previous database so SQLite
        # cannot replay old WAL frames onto the restored file.
        _cleanup_sidecars(db_path)
    finally:
        if staged_path is not None:
            _cleanup_sidecars(staged_path)
            staged_path.unlink(missing_ok=True)

    final_ok, final_messages = check_integrity(db_path, timeout=timeout)
    if not final_ok:
        raise MaintenanceError(f"restored database failed PRAGMA integrity_check: {'; '.join(final_messages)}")

    return {
        "input": str(input_path),
        "target": str(db_path),
        "size_bytes": db_path.stat().st_size,
        "integrity_ok": True,
        "integrity_check": final_messages,
    }


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    return {str(row[1]) for row in rows}


def prune_database(
    db_path: Path,
    *,
    days: int,
    vacuum: bool = False,
    dry_run: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Prune telemetry rows older than ``days`` and optionally checkpoint/VACUUM."""
    if days < 0:
        raise MaintenanceError("--days must be >= 0")
    _require_existing_file(db_path, "database")

    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    size_before = _file_sizes(db_path)["total_size_bytes"]
    deleted: dict[str, int] = {table: 0 for table in (*TELEMETRY_TABLES, "uploads")}
    wal_checkpoint: dict[str, int] | None = None
    vacuumed = False

    # Use autocommit mode (isolation_level=None) so explicit transactions and
    # VACUUM (which cannot run inside a transaction) behave deterministically.
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)) as conn:
        tables = _existing_tables(conn)

        uploads_where = "ts < ? AND output_path IS NOT NULL AND output_path != ''"
        if "uploads" in tables:
            upload_cols = _table_columns(conn, "uploads")
            if "status" in upload_cols:
                uploads_where = "ts < ? AND LOWER(status) IN ('completed', 'done')"

        if dry_run:
            for table in TELEMETRY_TABLES:
                if table in tables:
                    row = conn.execute(
                        f"SELECT COUNT(*) FROM {_quote_ident(table)} WHERE ts < ?",
                        (cutoff,),
                    ).fetchone()
                    deleted[table] = int(row[0]) if row else 0
            if "uploads" in tables:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM uploads WHERE {uploads_where}",
                    (cutoff,),
                ).fetchone()
                deleted["uploads"] = int(row[0]) if row else 0
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in TELEMETRY_TABLES:
                    if table in tables:
                        cur = conn.execute(
                            f"DELETE FROM {_quote_ident(table)} WHERE ts < ?",
                            (cutoff,),
                        )
                        deleted[table] = max(cur.rowcount, 0)
                if "uploads" in tables:
                    cur = conn.execute(
                        f"DELETE FROM uploads WHERE {uploads_where}",
                        (cutoff,),
                    )
                    deleted["uploads"] = max(cur.rowcount, 0)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if ckpt is not None:
                wal_checkpoint = {
                    "busy": int(ckpt[0]),
                    "log_frames": int(ckpt[1]),
                    "checkpointed_frames": int(ckpt[2]),
                }

            if vacuum:
                conn.execute("VACUUM")
                vacuumed = True
                ckpt_after = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if ckpt_after is not None:
                    wal_checkpoint = {
                        "busy": int(ckpt_after[0]),
                        "log_frames": int(ckpt_after[1]),
                        "checkpointed_frames": int(ckpt_after[2]),
                    }

    size_after = _file_sizes(db_path)["total_size_bytes"]
    return {
        "db_path": str(db_path),
        "days": days,
        "cutoff": cutoff,
        "dry_run": dry_run,
        "deleted": deleted,
        "total_deleted": sum(deleted.values()),
        "wal_checkpoint": wal_checkpoint,
        "vacuumed": vacuumed,
        "size_before_bytes": size_before,
        "size_after_bytes": size_after,
    }


def _resolve_db_path(args: argparse.Namespace) -> Path:
    db_arg = getattr(args, "db", None)
    if db_arg:
        return Path(db_arg).expanduser()
    config = load_config(getattr(args, "config", None))
    return project_path(config["database"]["path"])


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.2f} MiB"


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help="path to SQLite database (defaults to configured database.path)",
    )
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to system_config.json",
    )

    parser = argparse.ArgumentParser(
        prog="db_maintenance.py",
        description="Production SQLite database maintenance CLI (backup, restore, check, prune).",
    )
    parser.add_argument("--db", default=None, help="path to SQLite database (defaults to configured database.path)")
    parser.add_argument("--config", default=None, help="path to system_config.json")

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_backup = subparsers.add_parser(
        "backup",
        parents=[common],
        help="create an online SQLite backup and verify it with PRAGMA integrity_check",
    )
    p_backup.add_argument("--output", required=True, help="destination path for the backup file")
    p_backup.add_argument(
        "--pages",
        type=int,
        default=256,
        help="pages to copy per step during online backup (-1 for all at once; default: 256)",
    )
    p_backup.add_argument("--json", action="store_true", help="emit JSON output")

    p_restore = subparsers.add_parser(
        "restore",
        parents=[common],
        help="verify a backup file with PRAGMA integrity_check and restore it",
    )
    p_restore.add_argument("--input", required=True, help="source backup file to restore from")
    p_restore.add_argument(
        "--yes",
        action="store_true",
        help="confirm overwriting the target database",
    )
    p_restore.add_argument("--json", action="store_true", help="emit JSON output")

    p_check = subparsers.add_parser(
        "check",
        parents=[common],
        help="run PRAGMA integrity_check, report journal mode, table row counts, and file size",
    )
    p_check.add_argument("--json", action="store_true", help="emit JSON output")

    p_prune = subparsers.add_parser(
        "prune",
        parents=[common],
        help="prune old telemetry rows and completed uploads older than N days",
    )
    p_prune.add_argument("--days", type=int, required=True, help="delete telemetry rows older than N days")
    p_prune.add_argument("--vacuum", action="store_true", help="run VACUUM after pruning and checkpointing")
    p_prune.add_argument("--dry-run", action="store_true", help="report rows that would be deleted without modifying DB")
    p_prune.add_argument("--json", action="store_true", help="emit JSON output")

    return parser


def _print_check(report: dict[str, Any]) -> None:
    status = "OK" if report["ok"] else "FAILED"
    print(f"Database:     {report['db_path']}")
    print(f"Integrity:    {status} ({', '.join(report['integrity_check'])})")
    print(f"Journal mode: {report['journal_mode']}")
    print(
        f"File size:    {_format_bytes(report['size_bytes'])} "
        f"(WAL: {_format_bytes(report['wal_size_bytes'])}, "
        f"SHM: {_format_bytes(report['shm_size_bytes'])}, "
        f"total: {_format_bytes(report['total_size_bytes'])})"
    )
    print(f"Tables ({len(report['tables'])}, {report['total_rows']} total rows):")
    for table, count in report["tables"].items():
        print(f"  {table}: {count}")


def _print_backup(report: dict[str, Any]) -> None:
    print(
        f"Backup created: {report['output']} "
        f"({_format_bytes(report['size_bytes'])}, integrity_check=ok)"
    )


def _print_restore(report: dict[str, Any]) -> None:
    print(
        f"Restored {report['input']} -> {report['target']} "
        f"({_format_bytes(report['size_bytes'])}, integrity_check=ok)"
    )


def _print_prune(report: dict[str, Any]) -> None:
    verb = "Would delete" if report["dry_run"] else "Deleted"
    print(f"{verb} {report['total_deleted']} rows older than {report['days']} days (cutoff {report['cutoff']}):")
    for table, count in report["deleted"].items():
        print(f"  {table}: {count}")
    if report["wal_checkpoint"] is not None:
        ckpt = report["wal_checkpoint"]
        print(
            f"WAL checkpoint (TRUNCATE): busy={ckpt['busy']} "
            f"log={ckpt['log_frames']} checkpointed={ckpt['checkpointed_frames']}"
        )
    if report["vacuumed"]:
        print("VACUUM: completed")
    print(
        f"Size: {_format_bytes(report['size_before_bytes'])} -> "
        f"{_format_bytes(report['size_after_bytes'])}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        db_path = _resolve_db_path(args)

        if args.command == "backup":
            report = backup_database(db_path, Path(args.output).expanduser(), pages=args.pages)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_backup(report)
            return 0

        if args.command == "restore":
            report = restore_database(db_path, Path(args.input).expanduser(), yes=args.yes)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_restore(report)
            return 0

        if args.command == "check":
            report = check_database(db_path)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_check(report)
            return 0 if report["ok"] else 1

        if args.command == "prune":
            report = prune_database(db_path, days=args.days, vacuum=args.vacuum, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_prune(report)
            return 0

        parser.error(f"unknown command: {args.command}")
        return 2
    except (MaintenanceError, sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
