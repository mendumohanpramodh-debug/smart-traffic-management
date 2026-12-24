from __future__ import annotations

import gzip
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.db import Database
from core.retention import RetentionPolicy, RetentionReport, RetentionService

FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _set_ts(db: Database, table: str, row_id: int, dt: datetime) -> None:
    with db._connect() as conn:
        conn.execute(f"UPDATE {table} SET ts=? WHERE id=?", (_iso(dt), row_id))


def _count_rows(db: Database, table: str) -> int:
    with db._connect() as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0])


def _seed_timed_tables(db: Database, now: datetime) -> dict[str, dict[str, int]]:
    """Insert rows at multiple ages (5d, 20d, 45d, 120d) into every timed table."""
    ages = {"5d": 5, "20d": 20, "45d": 45, "120d": 120}
    ids: dict[str, dict[str, int]] = {
        "violations": {},
        "signal_events": {},
        "lane_metrics": {},
        "audit_log": {},
    }
    for label, days_ago in ages.items():
        ts = now - timedelta(days=days_ago)

        vid = db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.9)
        _set_ts(db, "violations", vid, ts)
        ids["violations"][label] = vid

        with db._connect() as conn:
            cur = conn.execute(
                "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
                "VALUES (?,?,?,?,?,?)",
                (_iso(ts), "north", "RED", "GREEN", f"reason-{label}", 10.0),
            )
            ids["signal_events"][label] = int(cur.lastrowid)

            cur = conn.execute(
                "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
                (_iso(ts), "north", days_ago, "LIGHT"),
            )
            ids["lane_metrics"][label] = int(cur.lastrowid)

            cur = conn.execute(
                "INSERT INTO audit_log (ts, username, role, action, detail, ip) VALUES (?,?,?,?,?,?)",
                (_iso(ts), "admin", "admin", f"act-{label}", "ok", "127.0.0.1"),
            )
            ids["audit_log"][label] = int(cur.lastrowid)

    return ids


def test_policy_validation_and_from_config():
    policy = RetentionPolicy()
    assert policy.violations_days == 90
    assert policy.purge_expired_sessions is True

    zero_policy = RetentionPolicy(
        violations_days=0,
        signal_events_days=None,
        lane_metrics_days=0,
        audit_log_days=None,
        snapshot_days=None,
        purge_expired_sessions=False,
    )
    assert zero_policy.violations_days == 0
    assert zero_policy.signal_events_days is None

    with pytest.raises(ValueError, match="violations_days"):
        RetentionPolicy(violations_days=-1)

    with pytest.raises(ValueError, match="lane_metrics_days"):
        RetentionPolicy(lane_metrics_days=True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="purge_expired_sessions"):
        RetentionPolicy(purge_expired_sessions="yes")  # type: ignore[arg-type]

    from_cfg = RetentionPolicy.from_config({"retention": {"days": 60, "lane_metrics_days": 14}})
    assert from_cfg.violations_days == 60
    assert from_cfg.lane_metrics_days == 14
    assert from_cfg.audit_log_days == 60
    assert from_cfg.purge_expired_sessions is True


def test_per_table_cutoffs_and_boundary_behavior(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    _seed_timed_tables(db, FIXED_NOW)

    # Add a boundary row sitting *exactly* on the violations cutoff (should be kept: ts < cutoff).
    boundary_id = db.log_violation("FOOTPATH", lane_id="west")
    _set_ts(db, "violations", boundary_id, FIXED_NOW - timedelta(days=30))
    db.close()

    policy = RetentionPolicy(
        violations_days=30,      # purges 45d and 120d (2 rows); keeps 5d, 20d, and exact 30d boundary
        signal_events_days=60,   # purges 120d (1 row)
        lane_metrics_days=10,    # purges 20d, 45d, 120d (3 rows)
        audit_log_days=None,     # skipped (0 rows)
        snapshot_days=None,
        purge_expired_sessions=False,
    )

    service = RetentionService(db_path)
    report = service.run(policy, now=FIXED_NOW)

    assert isinstance(report, RetentionReport)
    assert report.dry_run is False
    assert report.counts_by_table == {
        "violations": 2,
        "signal_events": 1,
        "lane_metrics": 3,
        "audit_log": 0,
        "sessions": 0,
    }
    assert report.total_rows == 6
    assert report.cutoff_timestamps == {
        "violations": _iso(FIXED_NOW - timedelta(days=30)),
        "signal_events": _iso(FIXED_NOW - timedelta(days=60)),
        "lane_metrics": _iso(FIXED_NOW - timedelta(days=10)),
    }
    assert report.archived_files == []
    assert report.removed_snapshots == []

    # Verify remaining row counts in DB.
    db_check = Database(db_path)
    assert _count_rows(db_check, "violations") == 3
    assert _count_rows(db_check, "signal_events") == 3
    assert _count_rows(db_check, "lane_metrics") == 1
    assert _count_rows(db_check, "audit_log") == 4
    db_check.close()


def test_dry_run_leaves_db_snapshots_and_archives_untouched(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    snapshots_dir = tmp_path / "snapshots"
    archive_dir = tmp_path / "archives"
    snapshots_dir.mkdir()

    old_snap = snapshots_dir / "old_violation.jpg"
    old_snap.write_bytes(b"old-jpeg")
    orphan_snap = snapshots_dir / "orphan.jpg"
    orphan_snap.write_bytes(b"orphan-jpeg")

    db = Database(db_path)
    _seed_timed_tables(db, FIXED_NOW)
    old_vid = db.log_violation("RED_LIGHT", lane_id="south", snapshot=str(old_snap))
    _set_ts(db, "violations", old_vid, FIXED_NOW - timedelta(days=100))
    db.create_user("alice", "hash", "viewer")
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, username, created_at, expires_at, revoked_at) VALUES (?,?,?,?,NULL)",
            ("expired-hash", "alice", _iso(FIXED_NOW - timedelta(days=2)), _iso(FIXED_NOW - timedelta(hours=1))),
        )
    db.close()

    policy = RetentionPolicy(
        violations_days=30,
        signal_events_days=30,
        lane_metrics_days=30,
        audit_log_days=30,
        snapshot_days=30,
        purge_expired_sessions=True,
    )
    service = RetentionService(db_path, snapshots_dir=snapshots_dir, archive_dir=archive_dir)
    dry_report = service.run(policy, dry_run=True, archive=True, now=FIXED_NOW)

    assert dry_report.dry_run is True
    assert dry_report.counts_by_table == {
        "violations": 3,
        "signal_events": 2,
        "lane_metrics": 2,
        "audit_log": 2,
        "sessions": 1,
    }
    assert dry_report.archived_files == []
    assert set(dry_report.removed_snapshots) == {old_snap.resolve(), orphan_snap.resolve()}

    # Confirm nothing was mutated on disk or in SQLite.
    assert not archive_dir.exists()
    assert old_snap.exists()
    assert orphan_snap.exists()

    db_check = Database(db_path)
    assert _count_rows(db_check, "violations") == 5
    assert _count_rows(db_check, "signal_events") == 4
    assert _count_rows(db_check, "lane_metrics") == 4
    assert _count_rows(db_check, "audit_log") == 4
    assert _count_rows(db_check, "sessions") == 1
    db_check.close()


def test_gzipped_ndjson_archival_creation_and_content_validity(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    archive_dir = tmp_path / "archives"

    db = Database(db_path)
    _seed_timed_tables(db, FIXED_NOW)
    db.close()

    policy = RetentionPolicy(
        violations_days=30,      # 2 rows (45d, 120d)
        signal_events_days=200,  # 0 rows -> no archive file should be created
        lane_metrics_days=10,    # 3 rows (20d, 45d, 120d)
        audit_log_days=60,       # 1 row (120d)
        snapshot_days=None,
        purge_expired_sessions=False,
    )

    service = RetentionService(db_path, archive_dir=archive_dir)
    report = service.run(policy, dry_run=False, archive=True, now=FIXED_NOW)

    stamp = FIXED_NOW.strftime("%Y%m%dT%H%M%SZ")
    expected_names = {
        f"violations_{stamp}.ndjson.gz",
        f"lane_metrics_{stamp}.ndjson.gz",
        f"audit_log_{stamp}.ndjson.gz",
    }
    assert {p.name for p in report.archived_files} == expected_names
    assert not (archive_dir / f"signal_events_{stamp}.ndjson.gz").exists()

    # Validate gzip integrity and NDJSON line contents for every archive.
    by_name = {p.name: p for p in report.archived_files}

    with gzip.open(by_name[f"violations_{stamp}.ndjson.gz"], "rt", encoding="utf-8") as fh:
        v_records = [json.loads(line) for line in fh if line.strip()]
    assert len(v_records) == 2
    assert all(rec["type"] == "RED_LIGHT" and rec["lane_id"] == "north" for rec in v_records)
    assert all(rec["ts"] < _iso(FIXED_NOW - timedelta(days=30)) for rec in v_records)

    with gzip.open(by_name[f"lane_metrics_{stamp}.ndjson.gz"], "rt", encoding="utf-8") as fh:
        lm_records = [json.loads(line) for line in fh if line.strip()]
    assert len(lm_records) == 3
    assert {rec["vehicle_count"] for rec in lm_records} == {20, 45, 120}

    with gzip.open(by_name[f"audit_log_{stamp}.ndjson.gz"], "rt", encoding="utf-8") as fh:
        al_records = [json.loads(line) for line in fh if line.strip()]
    assert len(al_records) == 1
    assert al_records[0]["action"] == "act-120d"

    # Confirm archived rows were deleted from SQLite.
    db_check = Database(db_path)
    assert _count_rows(db_check, "violations") == 2
    assert _count_rows(db_check, "signal_events") == 4
    assert _count_rows(db_check, "lane_metrics") == 1
    assert _count_rows(db_check, "audit_log") == 3
    db_check.close()


def test_archive_requires_archive_dir(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    db.log_violation("RED_LIGHT", lane_id="north")
    db.close()

    service = RetentionService(db_path, archive_dir=None)
    with pytest.raises(ValueError, match="archive_dir"):
        service.run(RetentionPolicy(), archive=True, now=FIXED_NOW)


def test_expired_session_pruning_toggle(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    db.create_user("alice", "hash", "operator")
    with db._connect() as conn:
        # Expired 1 second ago
        conn.execute(
            "INSERT INTO sessions (session_id, username, created_at, expires_at, revoked_at) VALUES (?,?,?,?,NULL)",
            ("s-expired-1", "alice", _iso(FIXED_NOW - timedelta(hours=8)), _iso(FIXED_NOW - timedelta(seconds=1))),
        )
        # Expires exactly at FIXED_NOW (<= now, so expired)
        conn.execute(
            "INSERT INTO sessions (session_id, username, created_at, expires_at, revoked_at) VALUES (?,?,?,?,NULL)",
            ("s-expired-exact", "alice", _iso(FIXED_NOW - timedelta(hours=8)), _iso(FIXED_NOW)),
        )
        # Active session (expires in 1 hour)
        conn.execute(
            "INSERT INTO sessions (session_id, username, created_at, expires_at, revoked_at) VALUES (?,?,?,?,NULL)",
            ("s-active", "alice", _iso(FIXED_NOW - timedelta(hours=1)), _iso(FIXED_NOW + timedelta(hours=1))),
        )
    db.close()

    service = RetentionService(db_path)

    # First run with purge_expired_sessions=False -> nothing removed.
    skip_report = service.run(
        RetentionPolicy(
            violations_days=None,
            signal_events_days=None,
            lane_metrics_days=None,
            audit_log_days=None,
            snapshot_days=None,
            purge_expired_sessions=False,
        ),
        now=FIXED_NOW,
    )
    assert skip_report.counts_by_table["sessions"] == 0
    assert "sessions" not in skip_report.cutoff_timestamps

    # Second run with purge_expired_sessions=True -> only expired sessions removed.
    purge_report = service.run(
        RetentionPolicy(
            violations_days=None,
            signal_events_days=None,
            lane_metrics_days=None,
            audit_log_days=None,
            snapshot_days=None,
            purge_expired_sessions=True,
        ),
        now=FIXED_NOW,
    )
    assert purge_report.counts_by_table["sessions"] == 2
    assert purge_report.cutoff_timestamps["sessions"] == _iso(FIXED_NOW)

    db_check = Database(db_path)
    with db_check._connect() as conn:
        remaining = [r["session_id"] for r in conn.execute("SELECT session_id FROM sessions").fetchall()]
    assert remaining == ["s-active"]
    db_check.close()


def test_snapshot_cleanup_orphans_expired_and_shared(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()

    fresh_epoch = (FIXED_NOW - timedelta(days=1)).timestamp()
    expired_epoch = (FIXED_NOW - timedelta(days=40)).timestamp()

    # 1. Active fresh snapshot referenced by absolute path -> KEEP
    active_abs = snapshots_dir / "active_abs.jpg"
    active_abs.write_bytes(b"a")
    os.utime(active_abs, (fresh_epoch, fresh_epoch))

    # 2. Active fresh snapshot referenced by relative filename -> KEEP
    active_rel = snapshots_dir / "active_rel.jpg"
    active_rel.write_bytes(b"b")
    os.utime(active_rel, (fresh_epoch, fresh_epoch))

    # 3. Snapshot of a purged violation (even though file mtime is fresh) -> REMOVE
    purged_snap = snapshots_dir / "purged.jpg"
    purged_snap.write_bytes(b"c")
    os.utime(purged_snap, (fresh_epoch, fresh_epoch))

    # 4. Orphan snapshot (not referenced in DB at all) -> REMOVE
    orphan_snap = snapshots_dir / "orphan.jpg"
    orphan_snap.write_bytes(b"d")
    os.utime(orphan_snap, (fresh_epoch, fresh_epoch))

    # 5. Snapshot still referenced by a retained violation, but file mtime expired (> snapshot_days) -> REMOVE
    expired_mtime_snap = snapshots_dir / "expired_mtime.jpg"
    expired_mtime_snap.write_bytes(b"e")
    os.utime(expired_mtime_snap, (expired_epoch, expired_epoch))

    # 6. Shared snapshot referenced by both a purged and a retained violation -> KEEP
    shared_snap = snapshots_dir / "shared.jpg"
    shared_snap.write_bytes(b"f")
    os.utime(shared_snap, (fresh_epoch, fresh_epoch))

    db = Database(db_path)
    v1 = db.log_violation("RED_LIGHT", lane_id="north", snapshot=str(active_abs))
    _set_ts(db, "violations", v1, FIXED_NOW - timedelta(days=5))

    v2 = db.log_violation("RED_LIGHT", lane_id="north", snapshot="active_rel.jpg")
    _set_ts(db, "violations", v2, FIXED_NOW - timedelta(days=5))

    v3 = db.log_violation("RED_LIGHT", lane_id="south", snapshot=str(purged_snap))
    _set_ts(db, "violations", v3, FIXED_NOW - timedelta(days=100))

    v4 = db.log_violation("FOOTPATH", lane_id="east", snapshot=str(expired_mtime_snap))
    _set_ts(db, "violations", v4, FIXED_NOW - timedelta(days=10))

    v5_old = db.log_violation("RED_LIGHT", lane_id="west", snapshot=str(shared_snap))
    _set_ts(db, "violations", v5_old, FIXED_NOW - timedelta(days=100))
    v5_new = db.log_violation("RED_LIGHT", lane_id="west", snapshot=str(shared_snap))
    _set_ts(db, "violations", v5_new, FIXED_NOW - timedelta(days=2))
    db.close()

    policy = RetentionPolicy(
        violations_days=60,
        signal_events_days=None,
        lane_metrics_days=None,
        audit_log_days=None,
        snapshot_days=30,
        purge_expired_sessions=False,
    )
    service = RetentionService(db_path, snapshots_dir=snapshots_dir)
    report = service.run(policy, now=FIXED_NOW)

    assert report.counts_by_table["violations"] == 2
    assert set(report.removed_snapshots) == {
        purged_snap.resolve(),
        orphan_snap.resolve(),
        expired_mtime_snap.resolve(),
    }

    assert active_abs.exists()
    assert active_rel.exists()
    assert shared_snap.exists()
    assert not purged_snap.exists()
    assert not orphan_snap.exists()
    assert not expired_mtime_snap.exists()


def test_path_safety_guards_never_delete_outside_snapshots_dir(tmp_path: Path):
    db_path = tmp_path / "traffic.db"
    snapshots_dir = tmp_path / "snapshots"
    outside_dir = tmp_path / "outside"
    snapshots_dir.mkdir()
    outside_dir.mkdir()

    outside_abs = outside_dir / "secret_abs.jpg"
    outside_abs.write_bytes(b"keep-abs")

    outside_traversal = tmp_path / "secret_traversal.jpg"
    outside_traversal.write_bytes(b"keep-traversal")

    outside_symlink_target = outside_dir / "symlink_target.jpg"
    outside_symlink_target.write_bytes(b"keep-symlink-target")

    outside_nested_file = outside_dir / "nested_target.jpg"
    outside_nested_file.write_bytes(b"keep-nested")

    # Symlink file inside snapshots_dir pointing outside snapshots_dir
    escape_symlink = snapshots_dir / "escape_link.jpg"
    escape_symlink.symlink_to(outside_symlink_target)

    # Symlinked directory inside snapshots_dir pointing outside snapshots_dir
    escape_dir_link = snapshots_dir / "escape_dir"
    escape_dir_link.symlink_to(outside_dir, target_is_directory=True)

    # Legitimate orphan inside snapshots_dir that SHOULD be cleaned up
    legit_orphan = snapshots_dir / "legit_orphan.jpg"
    legit_orphan.write_bytes(b"remove-me")

    db = Database(db_path)
    # Purged violations referencing outside paths via absolute path and '../' traversal
    v_abs = db.log_violation("RED_LIGHT", lane_id="north", snapshot=str(outside_abs))
    _set_ts(db, "violations", v_abs, FIXED_NOW - timedelta(days=120))

    v_trav = db.log_violation("RED_LIGHT", lane_id="south", snapshot="../secret_traversal.jpg")
    _set_ts(db, "violations", v_trav, FIXED_NOW - timedelta(days=120))
    db.close()

    policy = RetentionPolicy(violations_days=30, snapshot_days=30, purge_expired_sessions=False)
    service = RetentionService(db_path, snapshots_dir=snapshots_dir)
    report = service.run(policy, now=FIXED_NOW)

    # Only the legitimate orphan inside snapshots_dir was removed.
    assert report.removed_snapshots == [legit_orphan.resolve()]
    assert not legit_orphan.exists()

    # Every outside file and symlink target must remain completely untouched.
    assert outside_abs.exists()
    assert outside_traversal.exists()
    assert outside_symlink_target.exists()
    assert outside_nested_file.exists()
    assert escape_symlink.is_symlink()
    assert escape_dir_link.is_symlink()


def test_edge_cases_missing_db_missing_snapshots_dir_naive_now_and_to_dict(tmp_path: Path):
    missing_db = tmp_path / "does_not_exist.db"
    service = RetentionService(missing_db)
    with pytest.raises(FileNotFoundError):
        service.run(RetentionPolicy(), now=FIXED_NOW)

    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    db.close()

    # Non-existent snapshots_dir is handled gracefully, and naive `now` is treated as UTC.
    naive_now = datetime(2026, 6, 15, 12, 0, 0)
    service_ok = RetentionService(db_path, snapshots_dir=tmp_path / "no_such_dir")
    report = service_ok.run(RetentionPolicy(), now=naive_now)

    assert report.removed_snapshots == []
    assert report.cutoff_timestamps["sessions"] == _iso(FIXED_NOW)

    serialized = report.to_dict()
    assert serialized["dry_run"] is False
    assert serialized["total_rows"] == 0
    assert serialized["archived_files"] == []
    assert serialized["removed_snapshots"] == []
    assert serialized["cutoff_timestamps"]["sessions"] == _iso(FIXED_NOW)
