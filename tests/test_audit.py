from __future__ import annotations

import json
import logging
import sqlite3

from core.audit import (
    ACTION_CONFIG_CHANGE,
    ACTION_DATA_EXPORT,
    ACTION_LOGIN_FAILURE,
    ACTION_LOGIN_SUCCESS,
    ACTION_LOGOUT,
    ACTION_PASSWORD_CHANGE,
    ACTION_SIGNAL_OVERRIDE,
    ACTION_VIDEO_UPLOAD,
    AUDIT_LOGGER_NAME,
    CANONICAL_ACTIONS,
    REDACTED_VALUE,
    AuditEvent,
    SecurityAuditLogger,
    redact_sensitive,
)
from core.db import Database


def test_canonical_action_constants_are_defined_and_unique():
    expected = {
        ACTION_LOGIN_SUCCESS,
        ACTION_LOGIN_FAILURE,
        ACTION_LOGOUT,
        ACTION_PASSWORD_CHANGE,
        ACTION_SIGNAL_OVERRIDE,
        ACTION_VIDEO_UPLOAD,
        ACTION_DATA_EXPORT,
        ACTION_CONFIG_CHANGE,
    }
    assert len(expected) == 8
    assert all(isinstance(action, str) and action for action in expected)
    assert CANONICAL_ACTIONS == expected


def test_structured_json_output_to_audit_logger(caplog):
    audit_logger = SecurityAuditLogger()
    event = AuditEvent(
        timestamp="2026-01-15T12:30:00+00:00",
        action=ACTION_SIGNAL_OVERRIDE,
        actor="operator1",
        outcome="success",
        resource="/api/override",
        client_ip="10.0.0.42",
        request_id="req-abc-123",
        details={"lane": "north", "duration_seconds": 30},
    )

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        returned = audit_logger.log(event)

    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1

    payload = json.loads(audit_records[0].getMessage())
    assert payload == {
        "timestamp": "2026-01-15T12:30:00+00:00",
        "action": ACTION_SIGNAL_OVERRIDE,
        "actor": "operator1",
        "outcome": "success",
        "resource": "/api/override",
        "client_ip": "10.0.0.42",
        "request_id": "req-abc-123",
        "details": {"lane": "north", "duration_seconds": 30},
    }
    assert returned.to_dict() == payload


def test_emit_convenience_method_sets_default_timestamp(caplog):
    audit_logger = SecurityAuditLogger()

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        event = audit_logger.emit(
            ACTION_DATA_EXPORT,
            actor="admin",
            outcome="success",
            resource="/api/audit",
            client_ip="127.0.0.1",
            request_id="req-99",
            details={"format": "csv", "rows": 25},
        )

    assert event.timestamp
    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1
    payload = json.loads(audit_records[0].getMessage())
    assert payload["action"] == ACTION_DATA_EXPORT
    assert payload["actor"] == "admin"
    assert payload["details"] == {"format": "csv", "rows": 25}


def test_secret_redaction_including_nested_dicts_and_lists(caplog):
    audit_logger = SecurityAuditLogger()
    original_details = {
        "username": "alice",
        "password": "plain-password",
        "token": "tok-123",
        "secret": "top-secret",
        "api_key": "key-456",
        "authorization": "Bearer abc.def.ghi",
        "cookie": "session=xyz",
        "nested": {
            "new_password": "new-plain-password",
            "X-API-Key": "nested-api-key",
            "Authorization": "Basic dXNlcjpwYXNz",
            "Set-Cookie": "sid=999",
            "safe_field": "keep-me",
            "deeper": {
                "client_secret": "deep-secret",
                "refresh_token": "deep-token",
                "lane": "east",
            },
        },
        "items": [
            {"access_token": "item-token", "id": 1},
            {"cookie": "item-cookie", "id": 2},
        ],
    }

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        sanitized = audit_logger.emit(
            ACTION_PASSWORD_CHANGE,
            actor="alice",
            outcome="success",
            resource="/account/password",
            client_ip="192.168.1.10",
            request_id="req-redact",
            details=original_details,
        )

    # Original caller dictionary must not be mutated
    assert original_details["password"] == "plain-password"
    assert original_details["nested"]["new_password"] == "new-plain-password"
    assert original_details["nested"]["deeper"]["client_secret"] == "deep-secret"

    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1
    raw_message = audit_records[0].getMessage()
    for leaked in (
        "plain-password",
        "tok-123",
        "top-secret",
        "key-456",
        "Bearer abc.def.ghi",
        "session=xyz",
        "new-plain-password",
        "nested-api-key",
        "Basic dXNlcjpwYXNz",
        "sid=999",
        "deep-secret",
        "deep-token",
        "item-token",
        "item-cookie",
    ):
        assert leaked not in raw_message

    details = json.loads(raw_message)["details"]
    assert details["username"] == "alice"
    assert details["password"] == REDACTED_VALUE
    assert details["token"] == REDACTED_VALUE
    assert details["secret"] == REDACTED_VALUE
    assert details["api_key"] == REDACTED_VALUE
    assert details["authorization"] == REDACTED_VALUE
    assert details["cookie"] == REDACTED_VALUE
    assert details["nested"]["new_password"] == REDACTED_VALUE
    assert details["nested"]["X-API-Key"] == REDACTED_VALUE
    assert details["nested"]["Authorization"] == REDACTED_VALUE
    assert details["nested"]["Set-Cookie"] == REDACTED_VALUE
    assert details["nested"]["safe_field"] == "keep-me"
    assert details["nested"]["deeper"] == {
        "client_secret": REDACTED_VALUE,
        "refresh_token": REDACTED_VALUE,
        "lane": "east",
    }
    assert details["items"] == [
        {"access_token": REDACTED_VALUE, "id": 1},
        {"cookie": REDACTED_VALUE, "id": 2},
    ]
    assert sanitized.details == details


def test_redact_sensitive_preserves_tuples_and_primitives():
    data = ({"password": "pw", "ok": 1}, "plain", 42)
    redacted = redact_sensitive(data)
    assert isinstance(redacted, tuple)
    assert redacted == ({"password": REDACTED_VALUE, "ok": 1}, "plain", 42)


def test_sqlite_persistence_with_core_database(tmp_path, caplog):
    db = Database(tmp_path / "traffic.db")
    audit_logger = SecurityAuditLogger(db=db)

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        audit_logger.emit(
            ACTION_LOGIN_SUCCESS,
            actor="admin",
            outcome="success",
            resource="/login",
            client_ip="10.1.2.3",
            request_id="req-db-1",
            details={"role": "admin", "password": "super-secret-password", "method": "session"},
        )

    rows = db.recent_audit(limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["username"] == "admin"
    assert row["role"] == "admin"
    assert row["action"] == ACTION_LOGIN_SUCCESS
    assert row["ip"] == "10.1.2.3"
    assert "super-secret-password" not in row["detail"]

    detail_data = json.loads(row["detail"])
    assert detail_data["outcome"] == "success"
    assert detail_data["resource"] == "/login"
    assert detail_data["request_id"] == "req-db-1"
    assert detail_data["details"]["password"] == REDACTED_VALUE
    assert detail_data["details"]["method"] == "session"


def test_sqlite_persistence_with_raw_connection(tmp_path):
    conn = sqlite3.connect(tmp_path / "raw_audit.db")
    conn.row_factory = sqlite3.Row
    try:
        audit_logger = SecurityAuditLogger(db=conn)
        audit_logger.emit(
            ACTION_VIDEO_UPLOAD,
            actor="operator2",
            outcome="success",
            resource="/upload",
            client_ip="172.16.0.5",
            request_id="req-raw-1",
            details={"filename": "clip.mp4", "api_key": "raw-secret-key"},
        )

        rows = conn.execute("SELECT * FROM audit_log").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["action"] == ACTION_VIDEO_UPLOAD
        assert row["actor"] == "operator2"
        assert row["outcome"] == "success"
        assert row["resource"] == "/upload"
        assert row["client_ip"] == "172.16.0.5"
        assert row["request_id"] == "req-raw-1"
        assert "raw-secret-key" not in row["details"]
        assert json.loads(row["details"]) == {
            "filename": "clip.mp4",
            "api_key": REDACTED_VALUE,
        }
    finally:
        conn.close()


def test_failure_safe_when_db_audit_raises(caplog):
    class FailingDB:
        def audit(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

    audit_logger = SecurityAuditLogger(db=FailingDB())

    with caplog.at_level(logging.INFO):
        event = audit_logger.emit(
            ACTION_LOGIN_FAILURE,
            actor="mallory",
            outcome="failure",
            resource="/login",
            client_ip="203.0.113.7",
            request_id="req-fail-1",
            details={"reason": "bad_credentials", "password": "wrong"},
        )

    assert event.action == ACTION_LOGIN_FAILURE
    assert event.details["password"] == REDACTED_VALUE

    # JSON record was still emitted cleanly to smart_traffic.audit
    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1
    payload = json.loads(audit_records[0].getMessage())
    assert payload["action"] == ACTION_LOGIN_FAILURE
    assert payload["actor"] == "mallory"
    assert payload["outcome"] == "failure"
    assert payload["details"]["password"] == REDACTED_VALUE

    # Internal warning logged separately so smart_traffic.audit remains valid JSON
    internal_warnings = [
        r for r in caplog.records if r.name == "core.audit" and r.levelno == logging.WARNING
    ]
    assert len(internal_warnings) == 1
    assert "database is locked" in internal_warnings[0].getMessage()


def test_failure_safe_when_raw_sqlite_connection_is_closed(caplog):
    conn = sqlite3.connect(":memory:")
    audit_logger = SecurityAuditLogger(db=conn)
    conn.close()

    with caplog.at_level(logging.INFO):
        event = audit_logger.emit(
            ACTION_CONFIG_CHANGE,
            actor="admin",
            outcome="success",
            resource="/config",
            client_ip="127.0.0.1",
            request_id="req-closed-db",
            details={"setting": "max_green", "secret": "s3cr3t"},
        )

    assert event.details["secret"] == REDACTED_VALUE
    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1
    payload = json.loads(audit_records[0].getMessage())
    assert payload["action"] == ACTION_CONFIG_CHANGE
    assert payload["details"]["secret"] == REDACTED_VALUE


def test_sqlite_persistence_with_raw_connection_on_existing_core_schema(tmp_path):
    db_path = tmp_path / "existing.db"
    Database(db_path)  # creates core/db.py audit_log schema (ts, username, role, action, detail, ip)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        audit_logger = SecurityAuditLogger(db=conn)
        audit_logger.emit(
            ACTION_LOGOUT,
            actor="viewer1",
            outcome="success",
            resource="/logout",
            client_ip="10.0.0.9",
            request_id="req-logout-1",
            details={"role": "viewer", "cookie": "sid=secret-cookie"},
        )

        rows = conn.execute("SELECT * FROM audit_log").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["username"] == "viewer1"
        assert row["role"] == "viewer"
        assert row["action"] == ACTION_LOGOUT
        assert row["ip"] == "10.0.0.9"
        assert "secret-cookie" not in row["detail"]
        parsed = json.loads(row["detail"])
        assert parsed["details"]["cookie"] == REDACTED_VALUE
    finally:
        conn.close()


def test_audit_event_handles_none_details_and_to_json(caplog):
    event = AuditEvent(
        timestamp="2026-01-01T00:00:00+00:00",
        action=ACTION_LOGIN_SUCCESS,
        actor="admin",
        outcome="success",
        details=None,  # type: ignore[arg-type]
    )
    assert json.loads(event.to_json())["details"] == {}

    audit_logger = SecurityAuditLogger()
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        sanitized = audit_logger.log(event)

    assert sanitized.details == {}
    audit_records = [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]
    assert len(audit_records) == 1
    assert json.loads(audit_records[0].getMessage())["details"] == {}
