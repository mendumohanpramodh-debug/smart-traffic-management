"""Self-contained unit tests for core.audit_schema."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
import uuid

import pytest

from core.audit_schema import (
    REDACTED,
    SCHEMA_VERSION,
    AuditAction,
    AuditEvent,
    AuditOutcome,
    sanitize_details,
    verify_audit_chain,
)


def _sample_event(**overrides) -> AuditEvent:
    base = {
        "event_id": "evt-0001",
        "timestamp_utc": "2026-12-24T08:00:00Z",
        "action": AuditAction.SIGNAL_OVERRIDE,
        "outcome": AuditOutcome.SUCCESS,
        "actor": "operator1",
        "actor_role": "operator",
        "resource": "lane:north",
        "source_ip": "192.0.2.10",
        "request_id": "req-abc-123",
        "details": {"duration_seconds": 30, "reason": "congestion"},
    }
    base.update(overrides)
    return AuditEvent(**base)


class TestAuditEnums:
    def test_audit_action_members(self) -> None:
        expected = {
            "AUTH_LOGIN",
            "AUTH_LOGOUT",
            "AUTH_FAILED",
            "SIGNAL_OVERRIDE",
            "EMERGENCY_PREEMPT",
            "CONFIG_UPDATED",
            "API_KEY_CREATED",
            "API_KEY_REVOKED",
            "DATA_EXPORTED",
            "UPLOAD_SUBMITTED",
            "VIOLATION_TRIAGED",
            "SYSTEM_STARTUP",
            "SYSTEM_SHUTDOWN",
        }
        assert {member.name for member in AuditAction} == expected
        for member in AuditAction:
            assert isinstance(member, str)
            assert member.value == member.name

    def test_audit_outcome_members(self) -> None:
        expected = {"SUCCESS", "FAILURE", "DENIED"}
        assert {member.name for member in AuditOutcome} == expected
        for member in AuditOutcome:
            assert isinstance(member, str)
            assert member.value == member.name


class TestAuditEventCreationAndValidation:
    def test_defaults_populated(self) -> None:
        event = AuditEvent(
            action=AuditAction.AUTH_LOGIN,
            outcome=AuditOutcome.SUCCESS,
            actor="admin",
        )
        # event_id is a valid UUID4 string
        parsed_uuid = uuid.UUID(event.event_id)
        assert parsed_uuid.version == 4
        assert event.timestamp_utc.endswith("Z")
        assert event.schema_version == SCHEMA_VERSION == "1.0"
        assert event.actor_role == ""
        assert event.resource == ""
        assert event.source_ip == ""
        assert event.request_id == ""
        assert event.details == {}

    def test_string_coercion_for_enums(self) -> None:
        event = AuditEvent(
            action="EMERGENCY_PREEMPT",  # type: ignore[arg-type]
            outcome="DENIED",  # type: ignore[arg-type]
            actor="viewer1",
        )
        assert event.action is AuditAction.EMERGENCY_PREEMPT
        assert event.outcome is AuditOutcome.DENIED

    def test_frozen_immutability(self) -> None:
        event = _sample_event()
        with pytest.raises(FrozenInstanceError):
            event.actor = "attacker"  # type: ignore[misc]

    def test_details_defensive_copy(self) -> None:
        raw = {"lane": "north", "nested": {"count": 5}}
        event = _sample_event(details=raw)
        raw["lane"] = "tampered"
        raw["nested"]["count"] = 999
        assert event.details == {"lane": "north", "nested": {"count": 5}}

        exported = event.to_dict()
        exported["details"]["lane"] = "mutated_export"
        assert event.details["lane"] == "north"

    @pytest.mark.parametrize("bad_action", ["UNKNOWN_ACTION", "", 123])
    def test_invalid_action_rejected(self, bad_action) -> None:
        with pytest.raises(ValueError):
            AuditEvent(action=bad_action, outcome=AuditOutcome.SUCCESS, actor="admin")

    @pytest.mark.parametrize("bad_outcome", ["MAYBE", "", 42])
    def test_invalid_outcome_rejected(self, bad_outcome) -> None:
        with pytest.raises(ValueError):
            AuditEvent(action=AuditAction.AUTH_LOGIN, outcome=bad_outcome, actor="admin")

    @pytest.mark.parametrize(
        "field_name,bad_value",
        [
            ("actor", ""),
            ("actor", "   "),
            ("event_id", ""),
            ("schema_version", ""),
            ("timestamp_utc", ""),
            ("timestamp_utc", "not-a-timestamp"),
            ("timestamp_utc", "2026-12-24T08:00:00"),  # naive timestamp without tz
        ],
    )
    def test_invalid_required_string_fields_rejected(self, field_name: str, bad_value: str) -> None:
        with pytest.raises(ValueError):
            _sample_event(**{field_name: bad_value})

    def test_non_mapping_details_rejected(self) -> None:
        with pytest.raises(TypeError):
            _sample_event(details=["not", "a", "dict"])

    def test_non_string_metadata_rejected(self) -> None:
        with pytest.raises(TypeError):
            _sample_event(source_ip=12345)


class TestSensitiveRedaction:
    def test_all_sensitive_keys_redacted(self) -> None:
        details = {
            "password": "s3cr3t-password",
            "secret": "top-secret",
            "token": "eyJhbGciOiJIUzI1NiJ9",
            "api_key": "ak_live_12345",
            "authorization": "Bearer abcdef",
            "cookie": "session=xyz",
            "safe_field": "visible",
        }
        event = _sample_event(details=details)
        for key in ("password", "secret", "token", "api_key", "authorization", "cookie"):
            assert event.details[key] == REDACTED
        assert event.details["safe_field"] == "visible"

    def test_case_insensitive_and_compound_sensitive_keys(self) -> None:
        details = {
            "UserPassword": "pw1",
            "new_password": "pw2",
            "client_secret": "cs",
            "access_token": "tok",
            "X-API-Key": "key123",
            "Authorization": "Basic Zm9vOmJhcg==",
            "Set-Cookie": "sid=999",
            "lane": "east",
        }
        sanitized = sanitize_details(details)
        for key in (
            "UserPassword",
            "new_password",
            "client_secret",
            "access_token",
            "X-API-Key",
            "Authorization",
            "Set-Cookie",
        ):
            assert sanitized[key] == REDACTED
        assert sanitized["lane"] == "east"

    def test_nested_dicts_and_lists_redacted(self) -> None:
        details = {
            "request": {
                "headers": {"Authorization": "Bearer secret", "User-Agent": "pytest"},
                "items": [
                    {"name": "ok", "api_key": "k1"},
                    {"nested": {"password": "p1", "count": 2}},
                ],
            }
        }
        event = _sample_event(details=details)
        assert event.details["request"]["headers"]["Authorization"] == REDACTED
        assert event.details["request"]["headers"]["User-Agent"] == "pytest"
        assert event.details["request"]["items"][0] == {"name": "ok", "api_key": REDACTED}
        assert event.details["request"]["items"][1] == {
            "nested": {"password": REDACTED, "count": 2}
        }


class TestSerializationAndNdjson:
    def test_to_dict_and_from_dict_round_trip(self) -> None:
        event = _sample_event(details={"lane": "south", "token": "raw-secret"})
        as_dict = event.to_dict()
        assert as_dict["action"] == "SIGNAL_OVERRIDE"
        assert as_dict["outcome"] == "SUCCESS"
        assert as_dict["details"]["token"] == REDACTED
        assert as_dict["schema_version"] == "1.0"

        restored = AuditEvent.from_dict(as_dict)
        assert restored == event

    def test_ndjson_round_trip_and_single_line(self) -> None:
        event = _sample_event(
            resource="config/system_config.json",
            details={"note": "line1\nline2", "secret": "hidden"},
        )
        line = event.to_ndjson_line()
        assert "\n" not in line
        assert "\r" not in line

        decoded = json.loads(line)
        assert decoded["details"]["secret"] == REDACTED
        assert decoded["details"]["note"] == "line1\nline2"

        restored = AuditEvent.from_ndjson_line(line)
        assert restored == event

    def test_from_dict_missing_required_fields_raises(self) -> None:
        with pytest.raises(ValueError, match="Missing required audit event fields"):
            AuditEvent.from_dict({"actor": "admin"})

    def test_from_ndjson_line_invalid_inputs(self) -> None:
        with pytest.raises(ValueError):
            AuditEvent.from_ndjson_line("   ")
        with pytest.raises(ValueError):
            AuditEvent.from_ndjson_line('["not", "an", "object"]')


class TestHashChaining:
    def test_compute_event_hash_is_deterministic_and_sensitive(self) -> None:
        event = _sample_event()
        h1 = event.compute_event_hash()
        h2 = event.compute_event_hash("")
        assert h1 == h2
        assert len(h1) == 64
        assert all(c in "0123456789abcdef" for c in h1)

        # Different prev_hash produces different digest
        assert event.compute_event_hash("a" * 64) != h1

        # Different field produces different digest
        other = _sample_event(actor="operator2")
        assert other.compute_event_hash() != h1

    def test_verify_empty_chain(self) -> None:
        assert verify_audit_chain([]) is True

    def test_verify_valid_tuple_chain(self) -> None:
        events = [
            _sample_event(event_id="evt-1", action=AuditAction.SYSTEM_STARTUP, actor="system"),
            _sample_event(event_id="evt-2", action=AuditAction.AUTH_LOGIN, actor="admin"),
            _sample_event(event_id="evt-3", action=AuditAction.CONFIG_UPDATED, actor="admin"),
        ]
        chain: list[tuple[AuditEvent, str]] = []
        prev = ""
        for ev in events:
            digest = ev.compute_event_hash(prev)
            chain.append((ev, digest))
            prev = digest

        assert verify_audit_chain(chain) is True

    def test_verify_valid_dict_chain(self) -> None:
        events = [
            _sample_event(event_id="evt-1", action=AuditAction.API_KEY_CREATED, actor="admin"),
            _sample_event(event_id="evt-2", action=AuditAction.DATA_EXPORTED, actor="admin"),
        ]
        records: list[dict] = []
        prev = ""
        for ev in events:
            digest = ev.compute_event_hash(prev)
            rec = ev.to_dict()
            rec["prev_hash"] = prev
            rec["event_hash"] = digest
            records.append(rec)
            prev = digest

        assert verify_audit_chain(records) is True

    def test_verify_detects_tampered_event_in_tuple_chain(self) -> None:
        e1 = _sample_event(event_id="evt-1", actor="admin")
        e2 = _sample_event(event_id="evt-2", actor="operator1")
        e3 = _sample_event(event_id="evt-3", actor="operator1")

        h1 = e1.compute_event_hash("")
        h2 = e2.compute_event_hash(h1)
        h3 = e3.compute_event_hash(h2)

        # Tamper with middle event's actor while keeping original hashes
        e2_tampered = _sample_event(event_id="evt-2", actor="attacker")
        assert verify_audit_chain([(e1, h1), (e2_tampered, h2), (e3, h3)]) is False

        # Reordering breaks the chain
        assert verify_audit_chain([(e2, h2), (e1, h1), (e3, h3)]) is False

        # Dropping a middle event breaks the chain
        assert verify_audit_chain([(e1, h1), (e3, h3)]) is False

        # Altering a hash breaks the chain
        assert verify_audit_chain([(e1, h1), (e2, "0" * 64), (e3, h3)]) is False

    def test_verify_detects_tampered_dict_record(self) -> None:
        e1 = _sample_event(event_id="evt-1", details={"duration_seconds": 30})
        e2 = _sample_event(event_id="evt-2", details={"duration_seconds": 15})
        h1 = e1.compute_event_hash("")
        h2 = e2.compute_event_hash(h1)

        r1 = {**e1.to_dict(), "prev_hash": "", "event_hash": h1}
        r2 = {**e2.to_dict(), "prev_hash": h1, "event_hash": h2}
        assert verify_audit_chain([r1, r2]) is True

        # Tamper with details in r1
        r1_tampered = {**r1, "details": {"duration_seconds": 999}}
        assert verify_audit_chain([r1_tampered, r2]) is False

        # Tamper with prev_hash in r2
        r2_bad_prev = {**r2, "prev_hash": "f" * 64}
        assert verify_audit_chain([r1, r2_bad_prev]) is False

        # Missing event_hash
        r1_no_hash = e1.to_dict()
        assert verify_audit_chain([r1_no_hash]) is False
