"""Structured, immutable enterprise audit-event schema.

Provides stdlib-only data structures, automatic sensitive-field redaction,
canonical NDJSON serialization, and SHA-256 tamper-evident hash chaining
for compliance and forensic audit trails.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import hmac
import json
from typing import Any
import uuid

SCHEMA_VERSION: str = "1.0"
REDACTED: str = "[REDACTED]"
SENSITIVE_KEYS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "api_key",
    "authorization",
    "cookie",
)


class AuditAction(str, Enum):
    """Canonical enterprise audit actions."""

    AUTH_LOGIN = "AUTH_LOGIN"
    AUTH_LOGOUT = "AUTH_LOGOUT"
    AUTH_FAILED = "AUTH_FAILED"
    SIGNAL_OVERRIDE = "SIGNAL_OVERRIDE"
    EMERGENCY_PREEMPT = "EMERGENCY_PREEMPT"
    CONFIG_UPDATED = "CONFIG_UPDATED"
    API_KEY_CREATED = "API_KEY_CREATED"
    API_KEY_REVOKED = "API_KEY_REVOKED"
    DATA_EXPORTED = "DATA_EXPORTED"
    UPLOAD_SUBMITTED = "UPLOAD_SUBMITTED"
    VIOLATION_TRIAGED = "VIOLATION_TRIAGED"
    SYSTEM_STARTUP = "SYSTEM_STARTUP"
    SYSTEM_SHUTDOWN = "SYSTEM_SHUTDOWN"


class AuditOutcome(str, Enum):
    """Outcome classification for an audited action."""

    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    DENIED = "DENIED"


def _utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string ending in 'Z'."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_iso_utc_timestamp(value: str) -> None:
    """Validate that *value* is a non-empty timezone-aware ISO-8601 timestamp."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp_utc must be a non-empty ISO-8601 string")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp_utc: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp_utc must include timezone information: {value!r}")


def _is_sensitive_key(key: Any) -> bool:
    """Return True if *key* matches or contains a sensitive credential keyword."""
    normalized = str(key).strip().lower().replace("-", "_")
    return any(token in normalized for token in SENSITIVE_KEYS)


def _sanitize_value(value: Any) -> Any:
    """Recursively sanitize nested mappings and sequences while deep-copying."""
    if isinstance(value, Mapping):
        return sanitize_details(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item) for item in value)
    return copy.deepcopy(value)


def sanitize_details(details: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied dict with sensitive keys replaced by ``'[REDACTED]'``."""
    if not isinstance(details, Mapping):
        raise TypeError("details must be a mapping")
    sanitized: dict[str, Any] = {}
    for key, value in details.items():
        if _is_sensitive_key(key):
            sanitized[key] = REDACTED
        else:
            sanitized[key] = _sanitize_value(value)
    return sanitized


@dataclass(frozen=True)
class AuditEvent:
    """Immutable, structured audit event with automatic detail redaction."""

    action: AuditAction
    outcome: AuditOutcome
    actor: str
    actor_role: str = ""
    resource: str = ""
    source_ip: str = ""
    request_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.action, AuditAction):
            if isinstance(self.action, str):
                object.__setattr__(self, "action", AuditAction(self.action))
            else:
                raise ValueError(f"Invalid action: {self.action!r}")

        if not isinstance(self.outcome, AuditOutcome):
            if isinstance(self.outcome, str):
                object.__setattr__(self, "outcome", AuditOutcome(self.outcome))
            else:
                raise ValueError(f"Invalid outcome: {self.outcome!r}")

        for required_name in ("event_id", "actor", "schema_version"):
            val = getattr(self, required_name)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{required_name} must be a non-empty string")

        _validate_iso_utc_timestamp(self.timestamp_utc)

        for str_field in ("actor_role", "resource", "source_ip", "request_id"):
            val = getattr(self, str_field)
            if not isinstance(val, str):
                raise TypeError(f"{str_field} must be a string")

        sanitized = sanitize_details(self.details)
        object.__setattr__(self, "details", sanitized)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to a JSON-compatible dictionary."""
        return {
            "event_id": self.event_id,
            "timestamp_utc": self.timestamp_utc,
            "action": self.action.value,
            "outcome": self.outcome.value,
            "actor": self.actor,
            "actor_role": self.actor_role,
            "resource": self.resource,
            "source_ip": self.source_ip,
            "request_id": self.request_id,
            "details": copy.deepcopy(self.details),
            "schema_version": self.schema_version,
        }

    def to_ndjson_line(self) -> str:
        """Serialize the event as a single-line canonical JSON string."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditEvent:
        """Reconstruct and validate an ``AuditEvent`` from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError("data must be a mapping")

        required = ("action", "outcome", "actor")
        missing = [key for key in required if key not in data]
        if missing:
            raise ValueError(f"Missing required audit event fields: {', '.join(missing)}")

        raw_details = data.get("details")
        details = {} if raw_details is None else raw_details

        kwargs: dict[str, Any] = {
            "action": data["action"],
            "outcome": data["outcome"],
            "actor": data["actor"],
            "actor_role": data.get("actor_role", ""),
            "resource": data.get("resource", ""),
            "source_ip": data.get("source_ip", ""),
            "request_id": data.get("request_id", ""),
            "details": details,
        }
        if "event_id" in data and data["event_id"] is not None:
            kwargs["event_id"] = data["event_id"]
        if "timestamp_utc" in data and data["timestamp_utc"] is not None:
            kwargs["timestamp_utc"] = data["timestamp_utc"]
        if "schema_version" in data and data["schema_version"] is not None:
            kwargs["schema_version"] = data["schema_version"]

        return cls(**kwargs)

    @classmethod
    def from_ndjson_line(cls, line: str) -> AuditEvent:
        """Parse a single NDJSON line into an ``AuditEvent``."""
        if not isinstance(line, str) or not line.strip():
            raise ValueError("NDJSON line must be a non-empty string")
        parsed = json.loads(line)
        if not isinstance(parsed, Mapping):
            raise ValueError("NDJSON line must decode to a JSON object")
        return cls.from_dict(parsed)

    def compute_event_hash(self, prev_hash: str = "") -> str:
        """Compute a tamper-evident SHA-256 hex digest chained to *prev_hash*."""
        if not isinstance(prev_hash, str):
            raise TypeError("prev_hash must be a string")
        canonical_payload = self.to_ndjson_line()
        material = f"{prev_hash}:{canonical_payload}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()


def verify_audit_chain(
    events: Sequence[tuple[AuditEvent, str] | Mapping[str, Any]],
    initial_hash: str = "",
) -> bool:
    """Verify integrity of a tamper-evident SHA-256 audit hash chain.

    Accepts a sequence of either:
    - ``(AuditEvent, event_hash)`` tuples, or
    - dictionaries containing serialized ``AuditEvent`` fields plus
      ``"event_hash"`` (and optionally ``"prev_hash"``).

    Returns ``True`` if the chain is empty or every entry's hash matches the
    recomputed SHA-256 chain starting from *initial_hash*; ``False`` otherwise.
    """
    if not isinstance(initial_hash, str):
        return False

    prev_hash = initial_hash
    for entry in events:
        if isinstance(entry, tuple) and len(entry) == 2:
            event, recorded_hash = entry
            if not isinstance(event, AuditEvent) or not isinstance(recorded_hash, str):
                return False
        elif isinstance(entry, Mapping):
            recorded_hash = entry.get("event_hash")
            if not isinstance(recorded_hash, str) or not recorded_hash:
                return False
            if "prev_hash" in entry:
                recorded_prev = entry["prev_hash"]
                if not isinstance(recorded_prev, str) or not hmac.compare_digest(
                    recorded_prev, prev_hash
                ):
                    return False
            event_payload = {
                k: v for k, v in entry.items() if k not in ("event_hash", "prev_hash")
            }
            try:
                event = AuditEvent.from_dict(event_payload)
            except (TypeError, ValueError):
                return False
        else:
            return False

        expected_hash = event.compute_event_hash(prev_hash)
        if not hmac.compare_digest(expected_hash, recorded_hash):
            return False
        prev_hash = expected_hash

    return True
