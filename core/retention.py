"""Automated data retention and archival service for SQLite telemetry and snapshots.

Provides configurable per-table retention windows, optional atomic gzipped NDJSON
archival prior to deletion, expired session pruning, and path-safe cleanup of
orphan or expired violation snapshot files.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Telemetry and audit tables eligible for timestamp-based retention and archival.
# Tuple entries: (table_name, policy_field_name, timestamp_column)
_TIMED_TABLES: tuple[tuple[str, str, str], ...] = (
    ("violations", "violations_days", "ts"),
    ("signal_events", "signal_events_days", "ts"),
    ("lane_metrics", "lane_metrics_days", "ts"),
    ("audit_log", "audit_log_days", "ts"),
)


def _normalize_utc(value: datetime | None) -> datetime:
    """Return a timezone-aware UTC datetime, defaulting to the current UTC time."""
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    """Format a UTC datetime to match ``core.db.utc_now()`` ISO-8601 seconds."""
    return dt.isoformat(timespec="seconds")


def _validate_days(field_name: str, value: int | None) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative integer or None, got {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value!r}")


@dataclass
class RetentionPolicy:
    """Per-table retention windows in days.

    Setting any ``*_days`` field to ``None`` disables pruning for that target.
    Setting a value to ``0`` sets the cutoff to ``now`` (removing rows strictly
    older than ``now``).
    """

    violations_days: int | None = 90
    signal_events_days: int | None = 90
    lane_metrics_days: int | None = 30
    audit_log_days: int | None = 365
    snapshot_days: int | None = 90
    purge_expired_sessions: bool = True

    def __post_init__(self) -> None:
        for field_name in (
            "violations_days",
            "signal_events_days",
            "lane_metrics_days",
            "audit_log_days",
            "snapshot_days",
        ):
            _validate_days(field_name, getattr(self, field_name))
        if not isinstance(self.purge_expired_sessions, bool):
            raise ValueError("purge_expired_sessions must be a bool")

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> RetentionPolicy:
        """Build a ``RetentionPolicy`` from a system or retention config mapping."""
        section = config.get("retention", config) if isinstance(config, dict) else {}
        default_days = section.get("days", 90)
        return cls(
            violations_days=section.get("violations_days", default_days),
            signal_events_days=section.get("signal_events_days", default_days),
            lane_metrics_days=section.get("lane_metrics_days", default_days),
            audit_log_days=section.get("audit_log_days", default_days),
            snapshot_days=section.get("snapshot_days", default_days),
            purge_expired_sessions=bool(section.get("purge_expired_sessions", True)),
        )


@dataclass
class RetentionReport:
    """Structured summary produced by ``RetentionService.run``."""

    counts_by_table: dict[str, int] = field(default_factory=dict)
    archived_files: list[Path] = field(default_factory=list)
    removed_snapshots: list[Path] = field(default_factory=list)
    dry_run: bool = False
    cutoff_timestamps: dict[str, str] = field(default_factory=dict)

    @property
    def total_rows(self) -> int:
        return sum(self.counts_by_table.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts_by_table": dict(self.counts_by_table),
            "total_rows": self.total_rows,
            "archived_files": [str(p) for p in self.archived_files],
            "removed_snapshots": [str(p) for p in self.removed_snapshots],
            "dry_run": self.dry_run,
            "cutoff_timestamps": dict(self.cutoff_timestamps),
        }


def _is_within_directory(candidate: Path, root: Path) -> bool:
    """Return True if ``candidate`` resolves strictly inside ``root``."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return resolved != root and resolved.is_relative_to(root)


def _resolve_snapshot_ref(raw_ref: str, snapshots_root: Path) -> Path | None:
    """Resolve a DB snapshot reference if and only if it lies inside ``snapshots_root``."""
    cleaned = raw_ref.strip()
    if not cleaned:
        return None
    raw_path = Path(cleaned)
    candidates = [raw_path] if raw_path.is_absolute() else [raw_path, snapshots_root / raw_path]
    for candidate in candidates:
        if _is_within_directory(candidate, snapshots_root):
            return candidate.resolve()
    return None


def _write_ndjson_gz(archive_dir: Path, filename: str, rows: list[sqlite3.Row]) -> Path:
    """Atomically write ``rows`` as gzipped NDJSON into ``archive_dir / filename``."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    final_path = archive_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=archive_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with gzip.open(tmp_path, "wt", encoding="utf-8") as gz:
            for row in rows:
                gz.write(json.dumps(dict(row), sort_keys=True, ensure_ascii=False))
                gz.write("\n")
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path


class RetentionService:
    """Automated SQLite telemetry retention, archival, and snapshot cleanup service."""

    def __init__(
        self,
        db_path: str | Path,
        snapshots_dir: str | Path | None = None,
        archive_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.snapshots_dir = Path(snapshots_dir) if snapshots_dir is not None else None
        self.archive_dir = Path(archive_dir) if archive_dir is not None else None

    def run(
        self,
        policy: RetentionPolicy,
        dry_run: bool = False,
        archive: bool = False,
        now: datetime | None = None,
    ) -> RetentionReport:
        """Execute retention policy against the SQLite database and snapshots directory.

        Args:
            policy: Retention windows per table and snapshot directory.
            dry_run: When True, compute counts and candidate snapshots without
                modifying the database, writing archives, or deleting files.
            archive: When True (and ``dry_run`` is False), export purged rows from
                telemetry/audit tables to ``<archive_dir>/<table_name>_<timestamp>.ndjson.gz``
                before deleting them.
            now: Optional reference timestamp (UTC if naive). Defaults to current UTC time.
        """
        if not self.db_path.exists():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")
        if archive and self.archive_dir is None:
            raise ValueError("archive_dir must be provided when archive=True")

        now_utc = _normalize_utc(now)
        now_iso = _format_iso_utc(now_utc)
        archive_stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")

        cutoff_timestamps: dict[str, str] = {}
        table_cutoffs: dict[str, str] = {}
        for table_name, field_name, _ts_col in _TIMED_TABLES:
            days = getattr(policy, field_name)
            if days is not None:
                cutoff_iso = _format_iso_utc(now_utc - timedelta(days=days))
                table_cutoffs[table_name] = cutoff_iso
                cutoff_timestamps[table_name] = cutoff_iso

        if policy.purge_expired_sessions:
            cutoff_timestamps["sessions"] = now_iso

        snapshot_cutoff_dt: datetime | None = None
        if policy.snapshot_days is not None:
            snapshot_cutoff_dt = now_utc - timedelta(days=policy.snapshot_days)
            cutoff_timestamps["snapshots"] = _format_iso_utc(snapshot_cutoff_dt)

        counts_by_table: dict[str, int] = {table_name: 0 for table_name, _, _ in _TIMED_TABLES}
        counts_by_table["sessions"] = 0
        archived_files: list[Path] = []
        removed_snapshots: list[Path] = []

        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            existing_tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            if dry_run:
                for table_name, _, ts_col in _TIMED_TABLES:
                    cutoff_iso = table_cutoffs.get(table_name)
                    if cutoff_iso is None or table_name not in existing_tables:
                        continue
                    row = conn.execute(
                        f"SELECT COUNT(*) AS n FROM {table_name} WHERE {ts_col} < ?",
                        (cutoff_iso,),
                    ).fetchone()
                    counts_by_table[table_name] = int(row["n"]) if row else 0

                if policy.purge_expired_sessions and "sessions" in existing_tables:
                    row = conn.execute(
                        "SELECT COUNT(*) AS n FROM sessions WHERE expires_at <= ?",
                        (now_iso,),
                    ).fetchone()
                    counts_by_table["sessions"] = int(row["n"]) if row else 0

                removed_snapshots = self._cleanup_snapshots(
                    conn=conn,
                    existing_tables=existing_tables,
                    violations_cutoff=table_cutoffs.get("violations"),
                    snapshot_cutoff_dt=snapshot_cutoff_dt,
                    dry_run=True,
                )
            else:
                # Step 1: Export rows to gzipped NDJSON before mutating the database.
                if archive:
                    assert self.archive_dir is not None
                    for table_name, _, ts_col in _TIMED_TABLES:
                        cutoff_iso = table_cutoffs.get(table_name)
                        if cutoff_iso is None or table_name not in existing_tables:
                            continue
                        rows = conn.execute(
                            f"SELECT * FROM {table_name} WHERE {ts_col} < ? ORDER BY id",
                            (cutoff_iso,),
                        ).fetchall()
                        if rows:
                            filename = f"{table_name}_{archive_stamp}.ndjson.gz"
                            archived_path = _write_ndjson_gz(self.archive_dir, filename, rows)
                            archived_files.append(archived_path)

                # Step 2: Delete expired rows atomically inside a single transaction.
                with conn:
                    for table_name, _, ts_col in _TIMED_TABLES:
                        cutoff_iso = table_cutoffs.get(table_name)
                        if cutoff_iso is None or table_name not in existing_tables:
                            continue
                        cur = conn.execute(
                            f"DELETE FROM {table_name} WHERE {ts_col} < ?",
                            (cutoff_iso,),
                        )
                        counts_by_table[table_name] = cur.rowcount

                    if policy.purge_expired_sessions and "sessions" in existing_tables:
                        cur = conn.execute(
                            "DELETE FROM sessions WHERE expires_at <= ?",
                            (now_iso,),
                        )
                        counts_by_table["sessions"] = cur.rowcount

                # Step 3: Clean up orphan/expired snapshots strictly under snapshots_dir.
                removed_snapshots = self._cleanup_snapshots(
                    conn=conn,
                    existing_tables=existing_tables,
                    violations_cutoff=None,  # expired violations are already deleted
                    snapshot_cutoff_dt=snapshot_cutoff_dt,
                    dry_run=False,
                )
        finally:
            conn.close()

        return RetentionReport(
            counts_by_table=counts_by_table,
            archived_files=archived_files,
            removed_snapshots=removed_snapshots,
            dry_run=dry_run,
            cutoff_timestamps=cutoff_timestamps,
        )

    def _cleanup_snapshots(
        self,
        *,
        conn: sqlite3.Connection,
        existing_tables: set[str],
        violations_cutoff: str | None,
        snapshot_cutoff_dt: datetime | None,
        dry_run: bool,
    ) -> list[Path]:
        """Remove orphan or expired snapshot files strictly within ``self.snapshots_dir``."""
        if self.snapshots_dir is None or snapshot_cutoff_dt is None:
            return []
        if not self.snapshots_dir.exists() or not self.snapshots_dir.is_dir():
            return []

        snapshots_root = self.snapshots_dir.resolve()
        cutoff_epoch = snapshot_cutoff_dt.timestamp()

        remaining_refs: set[Path] = set()
        if "violations" in existing_tables:
            if violations_cutoff is not None:
                rows = conn.execute(
                    "SELECT DISTINCT snapshot FROM violations WHERE snapshot IS NOT NULL AND ts >= ?",
                    (violations_cutoff,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT snapshot FROM violations WHERE snapshot IS NOT NULL",
                ).fetchall()
            for row in rows:
                raw_snapshot = row["snapshot"]
                if not isinstance(raw_snapshot, str):
                    continue
                resolved = _resolve_snapshot_ref(raw_snapshot, snapshots_root)
                if resolved is not None:
                    remaining_refs.add(resolved)

        removed: list[Path] = []
        # Walk with followlinks=False so symlinked directories can never escape snapshots_root.
        for dirpath, _dirnames, filenames in os.walk(snapshots_root, followlinks=False):
            current_dir = Path(dirpath)
            if current_dir != snapshots_root and not _is_within_directory(current_dir, snapshots_root):
                continue
            for name in sorted(filenames):
                candidate = current_dir / name
                # Never follow or delete symlinks to prevent escaping snapshots_root.
                if candidate.is_symlink():
                    logger.warning("skipping symlink in snapshots_dir: %s", candidate)
                    continue
                if not _is_within_directory(candidate, snapshots_root):
                    logger.warning("skipping snapshot outside snapshots_dir: %s", candidate)
                    continue
                resolved = candidate.resolve()
                try:
                    stat = resolved.stat()
                except OSError:
                    continue

                is_orphan = resolved not in remaining_refs
                is_expired = stat.st_mtime < cutoff_epoch
                if not (is_orphan or is_expired):
                    continue

                if not dry_run:
                    try:
                        resolved.unlink()
                    except FileNotFoundError:
                        continue
                removed.append(resolved)

        return removed
