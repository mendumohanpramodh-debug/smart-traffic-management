"""GDPR Article 15 (Access/Portability) and Article 17 (Erasure) helpers.

This module operates directly against the SQLite schema defined in ``core/db.py``
using only the Python standard library so it can be run offline or in
restricted compliance workflows without loading ML weights or optional
dependencies.

Tables inspected / updated
--------------------------
* ``users``      – exported (excluding ``password_hash``); deleted on erasure.
* ``sessions``   – exported as counts & timestamps only (excluding ``session_id``
                   hashes/tokens); deleted on erasure.
* ``audit_log``  – user-attributed audit/override records exported; ``username``
                   anonymized and ``ip`` cleared on erasure to preserve audit
                   trail continuity.
* ``uploads``    – user-attributed upload records exported; ``username``
                   anonymized on erasure to preserve operational metrics.
* ``violations``, ``signal_events``, ``lane_metrics`` – non-PII traffic safety
                   telemetry; preserved intact on user erasure.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_db_path(db_path: str | Path) -> Path:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {path}")
    return path


def _validate_username(username: str) -> str:
    if not isinstance(username, str) or not username.strip():
        raise ValueError("username must be a non-empty string")
    return username


def _open_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _classify_session(row: sqlite3.Row, now_iso: str) -> str:
    if row["revoked_at"] is not None:
        return "revoked"
    if row["expires_at"] <= now_iso:
        return "expired"
    return "active"


def export_user_data(db_path: str | Path, username: str) -> dict[str, Any]:
    """Return a JSON-serializable GDPR Article 15 / 20 data portability bundle.

    Strictly excludes credential material (``password_hash``) and session token
    identifiers (both raw tokens and stored SHA-256 ``session_id`` hashes).

    Parameters
    ----------
    db_path:
        Path to the SQLite database created by ``core.db.Database``.
    username:
        Exact username of the data subject.

    Returns
    -------
    dict[str, Any]
        Structured export bundle containing profile metadata, session counts
        and timestamps, audit/override records, and upload records.
    """
    path = _validate_db_path(db_path)
    subject = _validate_username(username)
    now_iso = _utc_now()

    conn = _open_connection(path)
    try:
        user_profile: dict[str, Any] | None = None
        if _table_exists(conn, "users"):
            user_row = conn.execute(
                "SELECT id, username, role, active, created_at "
                "FROM users WHERE username = ?",
                (subject,),
            ).fetchone()
            if user_row is not None:
                user_profile = {
                    "id": int(user_row["id"]),
                    "username": str(user_row["username"]),
                    "role": str(user_row["role"]),
                    "active": bool(user_row["active"]),
                    "created_at": str(user_row["created_at"]),
                }

        session_records: list[dict[str, Any]] = []
        session_counts = {"total": 0, "active": 0, "revoked": 0, "expired": 0}
        if _table_exists(conn, "sessions"):
            rows = conn.execute(
                "SELECT created_at, expires_at, revoked_at "
                "FROM sessions WHERE username = ? ORDER BY created_at ASC",
                (subject,),
            ).fetchall()
            for row in rows:
                status = _classify_session(row, now_iso)
                session_counts["total"] += 1
                session_counts[status] += 1
                session_records.append(
                    {
                        "created_at": row["created_at"],
                        "expires_at": row["expires_at"],
                        "revoked_at": row["revoked_at"],
                        "status": status,
                    }
                )

        audit_records: list[dict[str, Any]] = []
        if _table_exists(conn, "audit_log"):
            rows = conn.execute(
                "SELECT id, ts, username, role, action, detail, ip "
                "FROM audit_log WHERE username = ? ORDER BY id ASC",
                (subject,),
            ).fetchall()
            audit_records = [
                {
                    "id": int(row["id"]),
                    "ts": row["ts"],
                    "username": row["username"],
                    "role": row["role"],
                    "action": row["action"],
                    "detail": row["detail"],
                    "ip": row["ip"],
                }
                for row in rows
            ]

        upload_records: list[dict[str, Any]] = []
        if _table_exists(conn, "uploads"):
            rows = conn.execute(
                "SELECT id, ts, filename, original_name, frames, detections, "
                "violations, output_path "
                "FROM uploads WHERE username = ? ORDER BY id ASC",
                (subject,),
            ).fetchall()
            upload_records = [
                {
                    "id": int(row["id"]),
                    "ts": row["ts"],
                    "filename": row["filename"],
                    "original_name": row["original_name"],
                    "frames": row["frames"],
                    "detections": row["detections"],
                    "violations": row["violations"],
                    "output_path": row["output_path"],
                }
                for row in rows
            ]
    finally:
        conn.close()

    return {
        "schema_version": SCHEMA_VERSION,
        "regulation": "GDPR Article 15 / Article 20",
        "exported_at": now_iso,
        "username": subject,
        "found": user_profile is not None,
        "user": user_profile,
        "sessions": {
            **session_counts,
            "records": session_records,
        },
        "audit_log": audit_records,
        "uploads": upload_records,
    }


def erase_user_data(
    db_path: str | Path,
    username: str,
    *,
    anonymize_audit_as: str = "deleted-user",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Perform transactional GDPR Article 17 erasure for a data subject.

    Operations performed atomically when ``dry_run=False``:
    1. Revokes and deletes all rows in ``sessions`` for ``username``.
    2. Anonymizes ``audit_log`` rows attributed to ``username`` by replacing
       ``username`` with ``anonymize_audit_as`` and clearing ``ip``, while
       preserving timestamp, role, action, and detail for road-safety audit
       continuity.
    3. Anonymizes ``uploads`` rows attributed to ``username`` by replacing
       ``username`` with ``anonymize_audit_as``.
    4. Deletes the user account from ``users``.
    5. Preserves traffic safety telemetry tables (``violations``,
       ``signal_events``, ``lane_metrics``) without modification.

    When ``dry_run=True``, zero database writes are executed and the returned
    receipt reports the exact records that would be affected.
    """
    path = _validate_db_path(db_path)
    subject = _validate_username(username)
    if not isinstance(anonymize_audit_as, str) or not anonymize_audit_as.strip():
        raise ValueError("anonymize_audit_as must be a non-empty string")
    if anonymize_audit_as == subject:
        raise ValueError("anonymize_audit_as must differ from username")

    now_iso = _utc_now()
    conn = _open_connection(path)
    try:
        has_users = _table_exists(conn, "users")
        has_sessions = _table_exists(conn, "sessions")
        has_audit = _table_exists(conn, "audit_log")
        has_uploads = _table_exists(conn, "uploads")

        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")

        try:
            users_matched = 0
            if has_users:
                row = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE username = ?",
                    (subject,),
                ).fetchone()
                users_matched = int(row[0]) if row else 0

            sessions_matched = 0
            active_sessions_matched = 0
            if has_sessions:
                row = conn.execute(
                    "SELECT COUNT(*) FROM sessions WHERE username = ?",
                    (subject,),
                ).fetchone()
                sessions_matched = int(row[0]) if row else 0
                active_row = conn.execute(
                    "SELECT COUNT(*) FROM sessions "
                    "WHERE username = ? AND revoked_at IS NULL AND expires_at > ?",
                    (subject, now_iso),
                ).fetchone()
                active_sessions_matched = int(active_row[0]) if active_row else 0

            audit_matched = 0
            if has_audit:
                row = conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE username = ?",
                    (subject,),
                ).fetchone()
                audit_matched = int(row[0]) if row else 0

            uploads_matched = 0
            if has_uploads:
                row = conn.execute(
                    "SELECT COUNT(*) FROM uploads WHERE username = ?",
                    (subject,),
                ).fetchone()
                uploads_matched = int(row[0]) if row else 0

            any_matched = any(
                (users_matched, sessions_matched, audit_matched, uploads_matched)
            )

            sessions_deleted = 0
            audit_anonymized = 0
            uploads_anonymized = 0
            user_deleted = False

            if not dry_run and any_matched:
                if has_sessions and sessions_matched:
                    cur = conn.execute(
                        "DELETE FROM sessions WHERE username = ?",
                        (subject,),
                    )
                    sessions_deleted = int(cur.rowcount)

                if has_audit and audit_matched:
                    cur = conn.execute(
                        "UPDATE audit_log SET username = ?, ip = '' WHERE username = ?",
                        (anonymize_audit_as, subject),
                    )
                    audit_anonymized = int(cur.rowcount)

                if has_uploads and uploads_matched:
                    cur = conn.execute(
                        "UPDATE uploads SET username = ? WHERE username = ?",
                        (anonymize_audit_as, subject),
                    )
                    uploads_anonymized = int(cur.rowcount)

                if has_users and users_matched:
                    cur = conn.execute(
                        "DELETE FROM users WHERE username = ?",
                        (subject,),
                    )
                    user_deleted = int(cur.rowcount) > 0

            if not dry_run:
                conn.execute("COMMIT")
        except Exception:
            if not dry_run and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    if not any_matched:
        status = "not_found"
    elif dry_run:
        status = "dry_run"
    else:
        status = "erased"

    return {
        "schema_version": SCHEMA_VERSION,
        "regulation": "GDPR Article 17",
        "processed_at": now_iso,
        "username": subject,
        "found": users_matched > 0,
        "dry_run": bool(dry_run),
        "anonymize_audit_as": anonymize_audit_as,
        "status": status,
        "summary": {
            "users_matched": users_matched,
            "sessions_matched": sessions_matched,
            "active_sessions_matched": active_sessions_matched,
            "audit_records_matched": audit_matched,
            "upload_records_matched": uploads_matched,
            "user_deleted": user_deleted,
            "sessions_deleted": sessions_deleted,
            "audit_records_anonymized": audit_anonymized,
            "upload_records_anonymized": uploads_anonymized,
            "telemetry_preserved": True,
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="GDPR Article 15 export and Article 17 erasure utility.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser("export", help="Export data-subject records (Article 15).")
    p_export.add_argument("--db", required=True, help="Path to SQLite database.")
    p_export.add_argument("--username", required=True, help="Target username.")
    p_export.add_argument("--output", help="Optional path to write JSON output.")

    p_erase = sub.add_parser("erase", help="Erase/anonymize data-subject records (Article 17).")
    p_erase.add_argument("--db", required=True, help="Path to SQLite database.")
    p_erase.add_argument("--username", required=True, help="Target username.")
    p_erase.add_argument(
        "--anonymize-as",
        default="deleted-user",
        help="Replacement label for anonymized audit/upload rows (default: deleted-user).",
    )
    p_erase.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview affected records without modifying the database.",
    )
    p_erase.add_argument("--output", help="Optional path to write JSON receipt.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "export":
        payload = export_user_data(args.db, args.username)
    else:
        payload = erase_user_data(
            args.db,
            args.username,
            anonymize_audit_as=args.anonymize_as,
            dry_run=args.dry_run,
        )

    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
