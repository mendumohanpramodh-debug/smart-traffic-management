"""Automated SQLite disaster-recovery (DR) backup -> corrupt -> restore -> verify drill.

Runs entirely inside an isolated temporary/work directory so any provided
source database is never mutated.

Usage:
    python scripts/dr_backup_restore_drill.py
    python scripts/dr_backup_restore_drill.py --db data/traffic.db --json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any


@dataclass(frozen=True)
class DrillStep:
    """Result of a single stage in the disaster-recovery drill."""

    name: str
    passed: bool
    duration_ms: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "duration_ms": self.duration_ms,
            "detail": self.detail,
        }


@dataclass
class DrillReport:
    """Aggregate report produced by a disaster-recovery drill run."""

    passed: bool
    source_db: str
    rto_ms: float
    row_counts_before: dict[str, int]
    row_counts_after: dict[str, int]
    steps: list[DrillStep]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "source_db": self.source_db,
            "rto_ms": self.rto_ms,
            "row_counts_before": dict(self.row_counts_before),
            "row_counts_after": dict(self.row_counts_after),
            "steps": [step.to_dict() for step in self.steps],
        }


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _check_integrity(db_path: Path) -> tuple[bool, str]:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        messages = [str(row[0]) for row in rows]
        if messages == ["ok"]:
            return True, "ok"
        return False, "; ".join(messages) if messages else "empty integrity_check result"
    except sqlite3.DatabaseError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            conn.close()


def _count_user_tables(db_path: Path) -> dict[str, int]:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        table_rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        counts: dict[str, int] = {}
        for (table_name,) in table_rows:
            quoted = _quote_ident(str(table_name))
            row = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            counts[str(table_name)] = int(row[0]) if row is not None else 0
        return counts
    finally:
        if conn is not None:
            conn.close()


def _seed_synthetic_db(db_path: Path) -> None:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE violations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                lane_id TEXT NOT NULL,
                type TEXT NOT NULL,
                confidence REAL NOT NULL
            );
            CREATE TABLE signal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                lane_id TEXT NOT NULL,
                previous_state TEXT,
                new_state TEXT NOT NULL,
                duration REAL
            );
            CREATE TABLE lane_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                lane_id TEXT NOT NULL,
                vehicle_count INTEGER NOT NULL,
                density_level TEXT NOT NULL
            );
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                username TEXT NOT NULL,
                action TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO violations (ts, lane_id, type, confidence) VALUES (?, ?, ?, ?)",
            [
                ("2026-01-01T00:00:01Z", "north", "red_light", 0.91),
                ("2026-01-01T00:00:05Z", "east", "footpath", 0.87),
                ("2026-01-01T00:00:12Z", "south", "red_light", 0.94),
            ],
        )
        conn.executemany(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, duration) VALUES (?, ?, ?, ?, ?)",
            [
                ("2026-01-01T00:00:00Z", "north", "RED", "GREEN", 20.0),
                ("2026-01-01T00:00:20Z", "north", "GREEN", "YELLOW", 3.0),
                ("2026-01-01T00:00:23Z", "north", "YELLOW", "RED", 1.0),
                ("2026-01-01T00:00:24Z", "east", "RED", "GREEN", 18.0),
            ],
        )
        conn.executemany(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?, ?, ?, ?)",
            [
                ("2026-01-01T00:00:00Z", "north", 7, "moderate"),
                ("2026-01-01T00:00:00Z", "east", 12, "high"),
            ],
        )
        conn.executemany(
            "INSERT INTO audit_log (ts, username, action) VALUES (?, ?, ?)",
            [
                ("2026-01-01T00:00:00Z", "admin", "dr_drill_seed"),
            ],
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def _snapshot_source_db(source_db: Path, live_db: Path) -> None:
    """Copy source_db and any WAL/SHM sidecars without opening or mutating source_db."""
    shutil.copy2(source_db, live_db)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{source_db}{suffix}")
        if sidecar.exists():
            shutil.copy2(sidecar, Path(f"{live_db}{suffix}"))


def _online_backup(src_db: Path, dst_db: Path) -> str:
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_db))
        dst_conn = sqlite3.connect(str(dst_db))
        src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    return _sha256_file(dst_db)


def _simulate_corruption(live_db: Path) -> None:
    """Remove local WAL/SHM sidecars and overwrite live_db with corrupt bytes."""
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{live_db}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    corrupt_payload = b"CORRUPTED-DR-DRILL-HEADER\x00" * 16
    live_db.write_bytes(corrupt_payload)


def _execute_drill_in_dir(source_db: Path | None, work_dir: Path) -> DrillReport:
    source_label = str(source_db) if source_db is not None else "synthetic"
    steps: list[DrillStep] = []
    row_counts_before: dict[str, int] = {}
    row_counts_after: dict[str, int] = {}
    rto_ms = 0.0

    work_dir.mkdir(parents=True, exist_ok=True)
    live_db = work_dir / "live.db"
    backup_db = work_dir / "backup.db"
    restored_db = work_dir / "restored.db"

    for artifact in (live_db, backup_db, restored_db):
        _remove_db_files(artifact)

    # Step 1: Prepare isolated live.db (seed synthetic WAL DB or snapshot source_db)
    t0 = time.perf_counter()
    try:
        if source_db is None:
            _seed_synthetic_db(live_db)
            steps.append(
                DrillStep(
                    name="prepare_live_db",
                    passed=True,
                    duration_ms=_elapsed_ms(t0),
                    detail=f"Seeded synthetic WAL SQLite database at {live_db.name}",
                )
            )
        else:
            if not source_db.exists() or not source_db.is_file():
                steps.append(
                    DrillStep(
                        name="prepare_live_db",
                        passed=False,
                        duration_ms=_elapsed_ms(t0),
                        detail=f"Source database does not exist or is not a file: {source_db}",
                    )
                )
                return DrillReport(
                    passed=False,
                    source_db=source_label,
                    rto_ms=rto_ms,
                    row_counts_before=row_counts_before,
                    row_counts_after=row_counts_after,
                    steps=steps,
                )
            _snapshot_source_db(source_db, live_db)
            steps.append(
                DrillStep(
                    name="prepare_live_db",
                    passed=True,
                    duration_ms=_elapsed_ms(t0),
                    detail=f"Snapshotted source DB into isolated {live_db.name}",
                )
            )
    except Exception as exc:
        steps.append(
            DrillStep(
                name="prepare_live_db",
                passed=False,
                duration_ms=_elapsed_ms(t0),
                detail=f"Failed to prepare isolated live DB: {type(exc).__name__}: {exc}",
            )
        )
        return DrillReport(
            passed=False,
            source_db=source_label,
            rto_ms=rto_ms,
            row_counts_before=row_counts_before,
            row_counts_after=row_counts_after,
            steps=steps,
        )

    # Step 2: Pre-backup integrity check and table row counts
    t0 = time.perf_counter()
    try:
        integrity_ok, integrity_detail = _check_integrity(live_db)
        if not integrity_ok:
            steps.append(
                DrillStep(
                    name="pre_backup_verify",
                    passed=False,
                    duration_ms=_elapsed_ms(t0),
                    detail=f"PRAGMA integrity_check failed: {integrity_detail}",
                )
            )
            return DrillReport(
                passed=False,
                source_db=source_label,
                rto_ms=rto_ms,
                row_counts_before=row_counts_before,
                row_counts_after=row_counts_after,
                steps=steps,
            )
        row_counts_before = _count_user_tables(live_db)
        total_rows = sum(row_counts_before.values())
        steps.append(
            DrillStep(
                name="pre_backup_verify",
                passed=True,
                duration_ms=_elapsed_ms(t0),
                detail=(
                    f"integrity_check=ok; {len(row_counts_before)} user tables, "
                    f"{total_rows} total rows"
                ),
            )
        )
    except Exception as exc:
        steps.append(
            DrillStep(
                name="pre_backup_verify",
                passed=False,
                duration_ms=_elapsed_ms(t0),
                detail=f"Pre-backup verification error: {type(exc).__name__}: {exc}",
            )
        )
        return DrillReport(
            passed=False,
            source_db=source_label,
            rto_ms=rto_ms,
            row_counts_before=row_counts_before,
            row_counts_after=row_counts_after,
            steps=steps,
        )

    # Step 3: Online SQLite .backup() + SHA-256 digest
    t0 = time.perf_counter()
    try:
        backup_sha256 = _online_backup(live_db, backup_db)
        steps.append(
            DrillStep(
                name="online_backup",
                passed=True,
                duration_ms=_elapsed_ms(t0),
                detail=f"Backed up to {backup_db.name} (sha256={backup_sha256})",
            )
        )
    except Exception as exc:
        steps.append(
            DrillStep(
                name="online_backup",
                passed=False,
                duration_ms=_elapsed_ms(t0),
                detail=f"Online backup failed: {type(exc).__name__}: {exc}",
            )
        )
        return DrillReport(
            passed=False,
            source_db=source_label,
            rto_ms=rto_ms,
            row_counts_before=row_counts_before,
            row_counts_after=row_counts_after,
            steps=steps,
        )

    # Step 4: Simulate catastrophic disk corruption and confirm integrity check fails
    t0 = time.perf_counter()
    try:
        _simulate_corruption(live_db)
        corrupt_ok, corrupt_detail = _check_integrity(live_db)
        if corrupt_ok:
            steps.append(
                DrillStep(
                    name="simulate_corruption",
                    passed=False,
                    duration_ms=_elapsed_ms(t0),
                    detail="Corrupted live.db unexpectedly passed PRAGMA integrity_check",
                )
            )
            return DrillReport(
                passed=False,
                source_db=source_label,
                rto_ms=rto_ms,
                row_counts_before=row_counts_before,
                row_counts_after=row_counts_after,
                steps=steps,
            )
        steps.append(
            DrillStep(
                name="simulate_corruption",
                passed=True,
                duration_ms=_elapsed_ms(t0),
                detail=f"Confirmed corruption detected ({corrupt_detail})",
            )
        )
    except Exception as exc:
        steps.append(
            DrillStep(
                name="simulate_corruption",
                passed=False,
                duration_ms=_elapsed_ms(t0),
                detail=f"Corruption simulation failed: {type(exc).__name__}: {exc}",
            )
        )
        return DrillReport(
            passed=False,
            source_db=source_label,
            rto_ms=rto_ms,
            row_counts_before=row_counts_before,
            row_counts_after=row_counts_after,
            steps=steps,
        )

    # Step 5: Restore backup -> restored.db, verify SHA-256, integrity, and row-count parity
    t0 = time.perf_counter()
    try:
        shutil.copy2(backup_db, restored_db)
        restored_sha256 = _sha256_file(restored_db)
        sha_match = restored_sha256 == backup_sha256
        restored_ok, restored_detail = _check_integrity(restored_db)
        if restored_ok:
            row_counts_after = _count_user_tables(restored_db)
        parity_ok = row_counts_after == row_counts_before
        rto_ms = _elapsed_ms(t0)

        step_passed = sha_match and restored_ok and parity_ok
        failures: list[str] = []
        if not sha_match:
            failures.append(f"sha256 mismatch ({restored_sha256} != {backup_sha256})")
        if not restored_ok:
            failures.append(f"integrity_check={restored_detail}")
        if not parity_ok:
            failures.append(
                f"row count mismatch (before={row_counts_before}, after={row_counts_after})"
            )

        detail = (
            f"Restored {restored_db.name}; sha256 verified, integrity_check=ok, "
            f"row counts matched across {len(row_counts_after)} tables"
            if step_passed
            else "; ".join(failures)
        )
        steps.append(
            DrillStep(
                name="restore_and_verify",
                passed=step_passed,
                duration_ms=rto_ms,
                detail=detail,
            )
        )
    except Exception as exc:
        rto_ms = _elapsed_ms(t0)
        steps.append(
            DrillStep(
                name="restore_and_verify",
                passed=False,
                duration_ms=rto_ms,
                detail=f"Restore/verify failed: {type(exc).__name__}: {exc}",
            )
        )

    all_passed = bool(steps) and all(step.passed for step in steps)
    return DrillReport(
        passed=all_passed,
        source_db=source_label,
        rto_ms=rto_ms,
        row_counts_before=row_counts_before,
        row_counts_after=row_counts_after,
        steps=steps,
    )


def run_dr_drill(
    source_db: Path | None = None,
    *,
    work_dir: Path | None = None,
) -> DrillReport:
    """Run an isolated SQLite backup -> corrupt -> restore -> verify DR drill.

    Never mutates ``source_db``. When ``work_dir`` is omitted, a temporary
    directory is created and cleaned up automatically.
    """
    resolved_source = Path(source_db) if source_db is not None else None
    if work_dir is not None:
        return _execute_drill_in_dir(resolved_source, Path(work_dir))

    with tempfile.TemporaryDirectory(prefix="dr-drill-") as tmp:
        return _execute_drill_in_dir(resolved_source, Path(tmp))


def _format_human_report(report: DrillReport) -> str:
    status = "PASS" if report.passed else "FAIL"
    lines = [
        f"DR Backup/Restore Drill: {status}",
        f"Source DB: {report.source_db}",
        f"RTO: {report.rto_ms:.3f} ms",
        "Steps:",
    ]
    for step in report.steps:
        mark = "PASS" if step.passed else "FAIL"
        lines.append(
            f"  [{mark}] {step.name} ({step.duration_ms:.3f} ms): {step.detail}"
        )
    lines.append(f"Row counts before: {report.row_counts_before}")
    lines.append(f"Row counts after:  {report.row_counts_after}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run an isolated SQLite disaster-recovery drill "
            "(backup -> corrupt -> restore -> verify) without mutating the source DB."
        )
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to an existing SQLite database to snapshot and test (default: synthetic WAL DB).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the drill report as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_dr_drill(source_db=args.db)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(_format_human_report(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
