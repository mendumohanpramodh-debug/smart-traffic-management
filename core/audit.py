"""Structured security audit logging for enterprise compliance.

Provides:
- ``AuditEvent`` dataclass capturing who did what, when, where, and whether it succeeded.
- Canonical action constants for security-relevant events.
- ``SecurityAuditLogger`` that emits pure-JSON audit records to the dedicated
  ``smart_traffic.audit`` logger and optionally persists events to a SQLite
  ``audit_log`` table in a failure-safe manner, while automatically redacting
  sensitive fields in ``details``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Canonical security audit action constants
ACTION_LOGIN_SUCCESS = "auth.login.success"
ACTION_LOGIN_FAILURE = "auth.login.failure"
ACTION_LOGOUT = "auth.logout"
ACTION_PASSWORD_CHANGE = "auth.password_change"
ACTION_SIGNAL_OVERRIDE = "signal.override"
ACTION_VIDEO_UPLOAD = "video.upload"
ACTION_DATA_EXPORT = "data.export"
ACTION_CONFIG_CHANGE = "config.change"

CANONICAL_ACTIONS: frozenset[str] = frozenset(
    {
        ACTION_LOGIN_SUCCESS,
        ACTION_LOGIN_FAILURE,
        ACTION_LOGOUT,
        ACTION_PASSWORD_CHANGE,
        ACTION_SIGNAL_OVERRIDE,
        ACTION_VIDEO_UPLOAD,
        ACTION_DATA_EXPORT,
        ACTION_CONFIG_CHANGE,
    }
)

AUDIT_LOGGER_NAME = "smart_traffic.audit"
REDACTED_VALUE = "[REDACTED]"
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "token",
        "secret",
        "api_key",
        "authorization",
        "cookie",
    }
)

_AUDIT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT,
    outcome TEXT NOT NULL,
    resource TEXT,
    client_ip TEXT,
    request_id TEXT,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp);
"""

_internal_logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def _is_sensitive_key(key: Any, sensitive_keys: frozenset[str]) -> bool:
    normalized = _normalize_key(key)
    return any(secret_key in normalized for secret_key in sensitive_keys)


def redact_sensitive(
    value: Any,
    sensitive_keys: Iterable[str] = SENSITIVE_KEYS,
) -> Any:
    """Recursively redact sensitive keys in mappings without mutating input."""
    normalized_keys = frozenset(_normalize_key(k) for k in sensitive_keys)

    def _walk(obj: Any) -> Any:
        if isinstance(obj, Mapping):
            sanitized: dict[Any, Any] = {}
            for k, v in obj.items():
                if _is_sensitive_key(k, normalized_keys):
                    sanitized[k] = REDACTED_VALUE
                else:
                    sanitized[k] = _walk(v)
            return sanitized
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(_walk(item) for item in obj)
        return obj

    return _walk(value)


@dataclass
class AuditEvent:
    """Structured representation of a security-relevant audit event."""

    timestamp: str = field(default_factory=_utc_now)
    action: str = ""
    actor: str = "anonymous"
    outcome: str = "success"
    resource: str | None = None
    client_ip: str | None = None
    request_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "action": self.action,
            "actor": self.actor,
            "outcome": self.outcome,
            "resource": self.resource,
            "client_ip": self.client_ip,
            "request_id": self.request_id,
            "details": self.details if self.details is not None else {},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, default=str)


class SecurityAuditLogger:
    """Emit structured JSON audit logs and optionally persist them to SQLite.

    Sensitive keys inside ``details`` (including nested dicts and lists) are
    automatically redacted before emitting to the ``smart_traffic.audit`` logger
    and before writing to SQLite.  Database write failures are caught and logged
    internally so they never interrupt request handling or prevent JSON log
    emission.
    """

    def __init__(
        self,
        db: Any | None = None,
        *,
        logger_name: str = AUDIT_LOGGER_NAME,
        sensitive_keys: Iterable[str] | None = None,
    ) -> None:
        self._db = db
        self._logger = logging.getLogger(logger_name)
        self._sensitive_keys = (
            frozenset(_normalize_key(k) for k in sensitive_keys)
            if sensitive_keys is not None
            else SENSITIVE_KEYS
        )
        if isinstance(self._db, sqlite3.Connection):
            self._ensure_sqlite_table(self._db)

    @property
    def logger(self) -> logging.Logger:
        return self._logger

    def log(self, event: AuditEvent) -> AuditEvent:
        """Redact, emit as structured JSON, and optionally persist ``event``."""
        raw_details = event.details if isinstance(event.details, Mapping) else {}
        sanitized_details = redact_sensitive(raw_details, self._sensitive_keys)
        sanitized_event = AuditEvent(
            timestamp=event.timestamp or _utc_now(),
            action=event.action,
            actor=event.actor,
            outcome=event.outcome,
            resource=event.resource,
            client_ip=event.client_ip,
            request_id=event.request_id,
            details=sanitized_details,
        )

        # Always emit the structured JSON record to the dedicated audit logger first.
        self._logger.info(sanitized_event.to_json())

        # Persist to SQLite if a DB handle was supplied, without ever raising.
        if self._db is not None:
            self._persist_safe(sanitized_event)

        return sanitized_event

    def emit(
        self,
        action: str,
        actor: str = "anonymous",
        *,
        outcome: str = "success",
        resource: str | None = None,
        client_ip: str | None = None,
        request_id: str | None = None,
        details: Mapping[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> AuditEvent:
        """Build an ``AuditEvent`` and record it via :meth:`log`."""
        event = AuditEvent(
            timestamp=timestamp or _utc_now(),
            action=action,
            actor=actor,
            outcome=outcome,
            resource=resource,
            client_ip=client_ip,
            request_id=request_id,
            details=dict(details) if details is not None else {},
        )
        return self.log(event)

    # -- persistence helpers --------------------------------------------

    def _ensure_sqlite_table(self, conn: sqlite3.Connection) -> None:
        try:
            with conn:
                conn.executescript(_AUDIT_TABLE_DDL)
        except Exception as exc:
            _internal_logger.warning("failed to initialize audit_log table: %s", exc)

    def _persist_safe(self, event: AuditEvent) -> None:
        try:
            self._persist(event)
        except Exception as exc:
            _internal_logger.warning(
                "failed to persist security audit event action=%s actor=%s: %s",
                event.action,
                event.actor,
                exc,
            )

    def _persist(self, event: AuditEvent) -> None:
        db = self._db
        if isinstance(db, sqlite3.Connection):
            self._persist_sqlite_connection(db, event)
            return

        # Support core.db.Database or any duck-typed handle providing .audit(...)
        audit_fn = getattr(db, "audit", None)
        if callable(audit_fn):
            role = event.details.get("role") if isinstance(event.details, Mapping) else None
            detail_payload = json.dumps(
                {
                    "outcome": event.outcome,
                    "resource": event.resource,
                    "request_id": event.request_id,
                    "details": event.details,
                },
                sort_keys=True,
                default=str,
            )
            audit_fn(
                event.actor,
                str(role) if role is not None else None,
                event.action,
                detail_payload,
                event.client_ip or "",
            )
            return

        raise TypeError(f"Unsupported database handle for audit persistence: {type(db).__name__}")

    def _persist_sqlite_connection(self, conn: sqlite3.Connection, event: AuditEvent) -> None:
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(audit_log)").fetchall()
        }
        if not columns:
            conn.executescript(_AUDIT_TABLE_DDL)
            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(audit_log)").fetchall()
            }

        if {"timestamp", "action", "actor", "outcome", "resource", "client_ip", "request_id", "details"}.issubset(
            columns
        ):
            with conn:
                conn.execute(
                    "INSERT INTO audit_log "
                    "(timestamp, action, actor, outcome, resource, client_ip, request_id, details) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.timestamp,
                        event.action,
                        event.actor,
                        event.outcome,
                        event.resource,
                        event.client_ip,
                        event.request_id,
                        json.dumps(event.details, sort_keys=True, default=str),
                    ),
                )
        elif {"ts", "username", "role", "action", "detail", "ip"}.issubset(columns):
            role = event.details.get("role") if isinstance(event.details, Mapping) else None
            detail_payload = json.dumps(
                {
                    "outcome": event.outcome,
                    "resource": event.resource,
                    "request_id": event.request_id,
                    "details": event.details,
                },
                sort_keys=True,
                default=str,
            )
            with conn:
                conn.execute(
                    "INSERT INTO audit_log (ts, username, role, action, detail, ip) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event.timestamp,
                        event.actor,
                        str(role) if role is not None else None,
                        event.action,
                        detail_payload,
                        event.client_ip or "",
                    ),
                )
        else:
            raise sqlite3.OperationalError(
                f"Existing audit_log table has unsupported columns: {sorted(columns)}"
            )


__all__ = [
    "ACTION_CONFIG_CHANGE",
    "ACTION_DATA_EXPORT",
    "ACTION_LOGIN_FAILURE",
    "ACTION_LOGIN_SUCCESS",
    "ACTION_LOGOUT",
    "ACTION_PASSWORD_CHANGE",
    "ACTION_SIGNAL_OVERRIDE",
    "ACTION_VIDEO_UPLOAD",
    "AUDIT_LOGGER_NAME",
    "AuditEvent",
    "CANONICAL_ACTIONS",
    "REDACTED_VALUE",
    "SENSITIVE_KEYS",
    "SecurityAuditLogger",
    "redact_sensitive",
]
