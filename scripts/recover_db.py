"""SQLite corruption recovery and WAL repair CLI tool for disaster recovery.

Examples:
    python scripts/recover_db.py data/traffic.db --check-only
    python scripts/recover_db.py data/traffic.db --check-only --json
    python scripts/recover_db.py data/traffic.db --wal-checkpoint --output data/recovered.db
    python scripts/recover_db.py data/traffic.db --in-place --json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"


class RecoveryError(RuntimeError):
    """Raised when a SQLite database cannot be checked or recovered."""


def _utc_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            pass


def _validate_sqlite_file(db_path: Path) -> None:
    if not db_path.exists():
        raise RecoveryError(f"Database file does not exist: {db_path}")
    if not db_path.is_file():
        raise RecoveryError(f"Database path is not a regular file: {db_path}")
    size = db_path.stat().st_size
    if size > 0:
        with db_path.open("rb") as handle:
            header = handle.read(len(SQLITE_HEADER_MAGIC))
        if header != SQLITE_HEADER_MAGIC:
            raise RecoveryError(
                f"File is not a valid SQLite 3 database (invalid header): {db_path}"
            )


def run_wal_checkpoint(conn: sqlite3.Connection) -> dict[str, int]:
    """Run PRAGMA wal_checkpoint(TRUNCATE) and return checkpoint counters."""
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if row is None:
        return {"busy": 0, "log": 0, "checkpointed": 0}
    return {
        "busy": int(row[0]),
        "log": int(row[1]),
        "checkpointed": int(row[2]),
    }


def _run_pragma_check(conn: sqlite3.Connection, pragma: str) -> list[str]:
    rows = conn.execute(f"PRAGMA {pragma}").fetchall()
    return [str(row[0]) for row in rows]


def _get_table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    counts: dict[str, int] = {}
    for (table_name,) in rows:
        quoted = _quote_ident(str(table_name))
        count = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
        counts[str(table_name)] = int(count)
    return counts


def _make_backup_path(source_path: Path) -> Path:
    ts = _utc_timestamp()
    candidate = Path(f"{source_path}.corrupt.{ts}.bak")
    if not candidate.exists():
        return candidate
    ts_us = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return Path(f"{source_path}.corrupt.{ts_us}.bak")


def check_database(db_path: Path, *, wal_checkpoint: bool = False) -> dict[str, Any]:
    """Run PRAGMA quick_check and PRAGMA integrity_check on a SQLite database."""
    db_path = Path(db_path)
    _validate_sqlite_file(db_path)

    report: dict[str, Any] = {
        "database": str(db_path),
        "mode": "check-only",
        "wal_checkpoint": None,
        "quick_check": [],
        "quick_check_ok": False,
        "integrity_check": [],
        "integrity_check_ok": False,
        "ok": False,
    }

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
        if wal_checkpoint:
            report["wal_checkpoint"] = run_wal_checkpoint(conn)
        quick = _run_pragma_check(conn, "quick_check")
        integrity = _run_pragma_check(conn, "integrity_check")
        report["quick_check"] = quick
        report["quick_check_ok"] = quick == ["ok"]
        report["integrity_check"] = integrity
        report["integrity_check_ok"] = integrity == ["ok"]
        report["ok"] = report["quick_check_ok"] and report["integrity_check_ok"]
    except sqlite3.DatabaseError as exc:
        raise RecoveryError(f"SQLite check failed for {db_path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()

    return report


def _rebuild_via_iterdump(source_conn: sqlite3.Connection, dest_path: Path) -> tuple[int, list[str]]:
    """Dump readable schema and rows via conn.iterdump() into a clean WAL-mode DB."""
    dest_conn = sqlite3.connect(str(dest_path), timeout=10, isolation_level=None)
    statements_executed = 0
    dump_errors: list[str] = []
    try:
        dest_conn.execute("PRAGMA foreign_keys=OFF")
        dest_conn.execute("PRAGMA journal_mode=WAL")
        in_tx = False
        try:
            for statement in source_conn.iterdump():
                stripped = statement.strip()
                if not stripped:
                    continue
                upper = stripped.upper()
                if upper == "BEGIN TRANSACTION;":
                    if not in_tx:
                        dest_conn.execute(stripped)
                        in_tx = True
                    continue
                if upper == "COMMIT;":
                    if in_tx:
                        dest_conn.execute(stripped)
                        in_tx = False
                    continue
                if upper == "ROLLBACK;":
                    if in_tx:
                        dest_conn.execute(stripped)
                        in_tx = False
                    continue
                try:
                    dest_conn.execute(stripped)
                    statements_executed += 1
                except sqlite3.DatabaseError as exc:
                    dump_errors.append(f"Statement failed: {exc}")
        except sqlite3.DatabaseError as exc:
            dump_errors.append(f"iterdump interrupted: {exc}")
        finally:
            if in_tx:
                try:
                    dest_conn.execute("COMMIT;")
                except sqlite3.DatabaseError:
                    try:
                        dest_conn.execute("ROLLBACK;")
                    except sqlite3.DatabaseError:
                        pass

        # Flush WAL frames into the main database file while preserving WAL mode
        # in the database header so atomic swaps are self-contained.
        run_wal_checkpoint(dest_conn)
    finally:
        dest_conn.close()

    return statements_executed, dump_errors


def recover_database(
    source_path: Path,
    output_path: Path | None = None,
    *,
    in_place: bool = False,
    wal_checkpoint: bool = False,
) -> dict[str, Any]:
    """Inspect and recover a SQLite database into a clean WAL-mode database."""
    source_path = Path(source_path)
    _validate_sqlite_file(source_path)

    if in_place and output_path is not None:
        raise RecoveryError("Cannot specify both --in-place and --output")

    if not in_place:
        if output_path is None:
            output_path = Path(f"{source_path}.recovered.db")
        else:
            output_path = Path(output_path)
        if output_path.resolve() == source_path.resolve():
            raise RecoveryError(
                "Output path matches source database; use --in-place for in-place recovery"
            )
        target_dir = output_path.parent
        target_dir.mkdir(parents=True, exist_ok=True)
    else:
        target_dir = source_path.parent

    report: dict[str, Any] = {
        "database": str(source_path),
        "mode": "in-place" if in_place else "output",
        "output": str(source_path if in_place else output_path),
        "backup": None,
        "wal_checkpoint": None,
        "source_quick_check": [],
        "source_quick_check_ok": False,
        "source_integrity_check": [],
        "source_integrity_check_ok": False,
        "recovered_integrity_check": [],
        "recovered_integrity_check_ok": False,
        "recovered_journal_mode": None,
        "statements_executed": 0,
        "table_counts": {},
        "total_rows": 0,
        "warnings": [],
        "ok": False,
    }

    fd, temp_name = tempfile.mkstemp(prefix=".recover_", suffix=".db", dir=str(target_dir))
    os.close(fd)
    temp_path = Path(temp_name)
    # Remove the empty placeholder file so SQLite initializes a fresh database cleanly.
    temp_path.unlink(missing_ok=True)

    source_conn: sqlite3.Connection | None = None
    try:
        try:
            source_conn = sqlite3.connect(str(source_path), timeout=10)
            if wal_checkpoint:
                try:
                    report["wal_checkpoint"] = run_wal_checkpoint(source_conn)
                except sqlite3.DatabaseError as exc:
                    report["warnings"].append(f"WAL checkpoint failed: {exc}")

            try:
                quick = _run_pragma_check(source_conn, "quick_check")
                report["source_quick_check"] = quick
                report["source_quick_check_ok"] = quick == ["ok"]
            except sqlite3.DatabaseError as exc:
                report["source_quick_check"] = [str(exc)]
                report["source_quick_check_ok"] = False

            try:
                integrity = _run_pragma_check(source_conn, "integrity_check")
                report["source_integrity_check"] = integrity
                report["source_integrity_check_ok"] = integrity == ["ok"]
            except sqlite3.DatabaseError as exc:
                report["source_integrity_check"] = [str(exc)]
                report["source_integrity_check_ok"] = False

            statements_executed, dump_errors = _rebuild_via_iterdump(source_conn, temp_path)
            report["statements_executed"] = statements_executed
            report["warnings"].extend(dump_errors)
        except sqlite3.DatabaseError as exc:
            raise RecoveryError(f"Failed to read source database {source_path}: {exc}") from exc
        finally:
            if source_conn is not None:
                source_conn.close()
                source_conn = None

        if not temp_path.exists():
            raise RecoveryError("Recovery produced no output database file")

        if report["statements_executed"] == 0 and report["warnings"]:
            raise RecoveryError(
                f"Unable to recover any schema or rows from {source_path}: "
                + "; ".join(report["warnings"])
            )

        # Verify the recovered database passes integrity_check == "ok" and is in WAL mode.
        verify_conn = sqlite3.connect(str(temp_path), timeout=10)
        try:
            journal_mode = str(verify_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            recovered_integrity = _run_pragma_check(verify_conn, "integrity_check")
            table_counts = _get_table_counts(verify_conn)
            run_wal_checkpoint(verify_conn)
        finally:
            verify_conn.close()

        _remove_sidecars(temp_path)

        report["recovered_journal_mode"] = journal_mode
        report["recovered_integrity_check"] = recovered_integrity
        report["recovered_integrity_check_ok"] = recovered_integrity == ["ok"]
        report["table_counts"] = table_counts
        report["total_rows"] = sum(table_counts.values())

        if not report["recovered_integrity_check_ok"]:
            raise RecoveryError(
                f"Recovered database failed PRAGMA integrity_check: {recovered_integrity}"
            )
        if journal_mode != "wal":
            raise RecoveryError(
                f"Recovered database is not in WAL mode (journal_mode={journal_mode})"
            )

        if in_place:
            backup_path = _make_backup_path(source_path)
            shutil.copy2(source_path, backup_path)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{source_path}{suffix}")
                if sidecar.exists():
                    shutil.copy2(sidecar, Path(f"{backup_path}{suffix}"))
            _remove_sidecars(source_path)
            os.replace(temp_path, source_path)
            report["backup"] = str(backup_path)
        else:
            assert output_path is not None
            _remove_sidecars(output_path)
            os.replace(temp_path, output_path)

        report["ok"] = True
        return report
    except Exception:
        _remove_sidecars(temp_path)
        temp_path.unlink(missing_ok=True)
        raise


def _format_text_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    mode = report.get("mode", "unknown")
    lines.append(f"Database: {report.get('database')}")
    lines.append(f"Mode:     {mode}")

    if report.get("error"):
        lines.append("Status:   ERROR")
        lines.append(f"Error:    {report['error']}")
        return "\n".join(lines)

    if report.get("wal_checkpoint") is not None:
        cp = report["wal_checkpoint"]
        lines.append(
            f"WAL checkpoint: busy={cp['busy']} log={cp['log']} checkpointed={cp['checkpointed']}"
        )

    if mode == "check-only":
        lines.append(f"PRAGMA quick_check:     {', '.join(report['quick_check'])}")
        lines.append(f"PRAGMA integrity_check: {', '.join(report['integrity_check'])}")
        lines.append(f"Status:   {'OK' if report['ok'] else 'FAILED'}")
        return "\n".join(lines)

    lines.append(f"Source quick_check:     {', '.join(report['source_quick_check'])}")
    lines.append(f"Source integrity_check: {', '.join(report['source_integrity_check'])}")
    lines.append(f"Output:                 {report['output']}")
    if report.get("backup"):
        lines.append(f"Forensic backup:        {report['backup']}")
    lines.append(f"Recovered journal_mode: {report['recovered_journal_mode']}")
    lines.append(
        f"Recovered integrity:    {', '.join(report['recovered_integrity_check'])}"
    )
    lines.append(f"Total recovered rows:   {report['total_rows']}")
    table_counts: dict[str, int] = report.get("table_counts", {})
    if table_counts:
        lines.append("Per-table row counts:")
        for table, count in table_counts.items():
            lines.append(f"  - {table}: {count}")
    if report.get("warnings"):
        lines.append("Warnings:")
        for warning in report["warnings"]:
            lines.append(f"  - {warning}")
    lines.append(f"Status:   {'OK' if report['ok'] else 'FAILED'}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SQLite corruption recovery and WAL repair CLI tool."
    )
    parser.add_argument(
        "db_path",
        nargs="?",
        default="data/traffic.db",
        help="Path to the target SQLite database (default: data/traffic.db)",
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--check-only",
        action="store_true",
        help="Run PRAGMA quick_check and integrity_check without modifying or rebuilding",
    )
    action_group.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Destination path for the recovered WAL-mode SQLite database",
    )
    action_group.add_argument(
        "--in-place",
        action="store_true",
        help="Copy original to <db>.corrupt.<timestamp>.bak and atomically swap recovered DB",
    )
    parser.add_argument(
        "--wal-checkpoint",
        action="store_true",
        help="Run PRAGMA wal_checkpoint(TRUNCATE) before checking/recovering",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit structured JSON report to stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db_path)

    try:
        if args.check_only:
            report = check_database(db_path, wal_checkpoint=args.wal_checkpoint)
        else:
            report = recover_database(
                db_path,
                output_path=args.output,
                in_place=args.in_place,
                wal_checkpoint=args.wal_checkpoint,
            )
    except (RecoveryError, OSError) as exc:
        error_report = {
            "database": str(db_path),
            "mode": "check-only" if args.check_only else ("in-place" if args.in_place else "output"),
            "ok": False,
            "error": str(exc),
        }
        if args.json_output:
            print(json.dumps(error_report, indent=2))
        else:
            print(_format_text_report(error_report), file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(report, indent=2))
    else:
        print(_format_text_report(report))

    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
