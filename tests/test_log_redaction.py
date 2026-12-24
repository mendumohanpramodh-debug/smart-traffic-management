"""Self-contained tests for core.log_redaction (no cv2, PyYAML, or model weights)."""

from __future__ import annotations

import copy
import io
import logging
from logging.handlers import MemoryHandler

import pytest

from core.log_redaction import (
    REDACTED,
    SecretRedactingFilter,
    redact_mapping,
    redact_text,
)


class TestRedactTextUrls:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "Connecting to rtsp://admin:s3cr3tPass@192.168.1.50:554/stream1",
                f"Connecting to rtsp://{REDACTED}@192.168.1.50:554/stream1",
            ),
            (
                "Fetching https://ops:p4ssw0rd@api.example.com/v1/status",
                f"Fetching https://{REDACTED}@api.example.com/v1/status",
            ),
            (
                "DB url postgres://traffic_user:db_secret@db.internal:5432/traffic",
                f"DB url postgres://{REDACTED}@db.internal:5432/traffic",
            ),
            (
                "Cache redis://:redispass@cache.local:6379/0",
                f"Cache redis://{REDACTED}@cache.local:6379/0",
            ),
            (
                "No creds rtsp://10.0.0.12:554/live/ch0",
                "No creds rtsp://10.0.0.12:554/live/ch0",
            ),
            (
                "Two urls rtsp://u1:p1@cam1/s1 and https://u2:p2@host2/s2",
                f"Two urls rtsp://{REDACTED}@cam1/s1 and https://{REDACTED}@host2/s2",
            ),
        ],
    )
    def test_url_credentials_redaction(self, raw: str, expected: str) -> None:
        assert redact_text(raw) == expected

    def test_rtsp_url_with_query_token(self) -> None:
        raw = "rtsp://cam:secret@10.0.0.5:554/live?token=abc123xyz"
        redacted = redact_text(raw)
        assert redacted == f"rtsp://{REDACTED}@10.0.0.5:554/live?token={REDACTED}"
        assert "cam:secret" not in redacted
        assert "abc123xyz" not in redacted


class TestRedactTextTokensAndSecrets:
    def test_bearer_tokens(self) -> None:
        assert (
            redact_text("Authorization: Bearer sk_live_abc123.def-456")
            == f"Authorization: Bearer {REDACTED}"
        )
        assert (
            redact_text("Received Bearer my-opaque-token_99 in header")
            == f"Received Bearer {REDACTED} in header"
        )
        # Idempotency
        once = redact_text("Authorization: Bearer tok_12345")
        assert redact_text(once) == once

    def test_basic_auth(self) -> None:
        assert (
            redact_text("Authorization: Basic dXNlcjpwYXNz")
            == f"Authorization: Basic {REDACTED}"
        )

    def test_jwt_redaction(self) -> None:
        jwt_sample = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwicm9sZSI6ImFkbWluIn0."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        redacted = redact_text(f"Presented token {jwt_sample} to endpoint")
        assert redacted == f"Presented token {REDACTED} to endpoint"
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("api_key=sk_live_98765", f"api_key={REDACTED}"),
            ("password=hunter2!", f"password={REDACTED}"),
            ("secret=top_secret_val", f"secret={REDACTED}"),
            ("token=tok-abc-123", f"token={REDACTED}"),
            ("X-API-Key: machine-key-42", f"X-API-Key: {REDACTED}"),
            ('password="my secret pass"', f'password="{REDACTED}"'),
            ("secret='single quoted'", f"secret='{REDACTED}'"),
            (
                '{"api_key": "k-123", "user": "operator"}',
                f'{{"api_key": "{REDACTED}", "user": "operator"}}',
            ),
            (
                "TRAFFIC_ADMIN_PASSWORD=ChangeMe!123 host=localhost",
                f"TRAFFIC_ADMIN_PASSWORD={REDACTED} host=localhost",
            ),
        ],
    )
    def test_key_value_secrets(self, raw: str, expected: str) -> None:
        assert redact_text(raw) == expected


class TestRedactTextEmails:
    def test_email_redacted_by_default(self) -> None:
        raw = "Alert sent to ops.team+alerts@traffic-control.example.org"
        assert redact_text(raw) == f"Alert sent to {REDACTED}"

    def test_email_toggle_disabled(self) -> None:
        raw = "Alert sent to ops@example.com with api_key=abc123"
        redacted = redact_text(raw, redact_emails=False)
        assert "ops@example.com" in redacted
        assert f"api_key={REDACTED}" in redacted
        assert "abc123" not in redacted

    def test_empty_string_passthrough(self) -> None:
        assert redact_text("") == ""


class TestRedactMapping:
    def test_recursive_redaction_and_non_mutation(self) -> None:
        original = {
            "user": "admin",
            "email": "admin@example.com",
            "password": "ChangeMe!123",
            "nested": {
                "api_key": "sk-12345",
                "X-API-Key": "machine-secret",
                "secret": "shhh",
                "access_token": "tok-xyz",
                "Authorization": "Bearer abc.def.ghi",
                "Cookie": "session=deadbeef",
                "private_key": "-----BEGIN PRIVATE KEY-----",
                "camera": "rtsp://cam:pw@192.168.1.10:554/stream",
            },
            "items": [
                "Bearer inline_token_123",
                {"token": "list_secret", "count": 7},
                ("rtsp://u:p@host/1", "ops@example.com"),
            ],
            "tags": {"contact:alice@example.com", "lane:north"},
            "active": True,
            "retries": 3,
            "missing": None,
        }
        snapshot = copy.deepcopy(original)

        redacted = redact_mapping(original)

        # Original structure must not be mutated at any level
        assert original == snapshot

        assert redacted["user"] == "admin"
        assert redacted["email"] == REDACTED
        assert redacted["password"] == REDACTED
        assert redacted["nested"]["api_key"] == REDACTED
        assert redacted["nested"]["X-API-Key"] == REDACTED
        assert redacted["nested"]["secret"] == REDACTED
        assert redacted["nested"]["access_token"] == REDACTED
        assert redacted["nested"]["Authorization"] == REDACTED
        assert redacted["nested"]["Cookie"] == REDACTED
        assert redacted["nested"]["private_key"] == REDACTED
        assert redacted["nested"]["camera"] == f"rtsp://{REDACTED}@192.168.1.10:554/stream"
        assert redacted["items"][0] == f"Bearer {REDACTED}"
        assert redacted["items"][1] == {"token": REDACTED, "count": 7}
        assert redacted["items"][2] == (f"rtsp://{REDACTED}@host/1", REDACTED)
        assert redacted["tags"] == {f"contact:{REDACTED}", "lane:north"}
        assert redacted["active"] is True
        assert redacted["retries"] == 3
        assert redacted["missing"] is None

    def test_redact_mapping_email_toggle(self) -> None:
        payload = {"contact": "ops@example.com", "password": "pw"}
        redacted = redact_mapping(payload, redact_emails=False)
        assert redacted == {"contact": "ops@example.com", "password": REDACTED}

    def test_redact_mapping_handles_cyclic_reference(self) -> None:
        cyclic: dict[str, object] = {"password": "pw"}
        cyclic["self"] = cyclic
        redacted = redact_mapping(cyclic)
        assert redacted["password"] == REDACTED
        assert redacted["self"] == REDACTED


class TestSecretRedactingFilter:
    def _make_logger(
        self, name: str, *, redact_emails: bool = True
    ) -> tuple[logging.Logger, io.StringIO, MemoryHandler]:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.filters.clear()
        logger.setLevel(logging.DEBUG)
        logger.propagate = False

        stream = io.StringIO()
        stream_handler = logging.StreamHandler(stream)
        stream_handler.setFormatter(
            logging.Formatter("%(levelname)s | %(message)s")
        )
        memory_handler = MemoryHandler(
            capacity=100, flushLevel=logging.CRITICAL + 1, target=stream_handler
        )
        memory_handler.addFilter(SecretRedactingFilter(redact_emails=redact_emails))
        logger.addHandler(memory_handler)
        return logger, stream, memory_handler

    def test_filter_redacts_formatted_args_and_messages(self) -> None:
        logger, stream, memory_handler = self._make_logger("test.redaction.stream")

        logger.info(
            "Opening stream %s with api_key=%s",
            "rtsp://admin:pass123@10.0.0.8:554/main",
            "super_secret_key",
        )
        logger.warning("Authorization: Bearer tok_live_999 for alice@example.com")
        logger.error(
            "DB config %(dsn)s",
            {"dsn": "postgres://dbu:dbp@db.local:5432/app"},
        )

        assert len(memory_handler.buffer) == 3
        memory_handler.flush()
        output = stream.getvalue()

        assert f"rtsp://{REDACTED}@10.0.0.8:554/main" in output
        assert f"api_key={REDACTED}" in output
        assert f"Authorization: Bearer {REDACTED}" in output
        assert f"postgres://{REDACTED}@db.local:5432/app" in output

        for leaked in ("pass123", "super_secret_key", "tok_live_999", "alice@example.com", "dbu:dbp"):
            assert leaked not in output

    def test_filter_redacts_extra_structured_fields(self) -> None:
        logger, _, memory_handler = self._make_logger("test.redaction.extra")

        logger.info(
            "Camera auth event",
            extra={
                "api_key": "raw-api-key",
                "camera_url": "rtsp://root:toor@192.168.0.2/h264",
                "payload": {"password": "pw", "operator": "bob@example.com"},
            },
        )

        assert len(memory_handler.buffer) == 1
        rec = memory_handler.buffer[0]
        assert rec.api_key == REDACTED
        assert rec.camera_url == f"rtsp://{REDACTED}@192.168.0.2/h264"
        assert rec.payload == {"password": REDACTED, "operator": REDACTED}

    def test_filter_returns_true_and_handles_email_toggle(self) -> None:
        logger, stream, memory_handler = self._make_logger(
            "test.redaction.emails_off", redact_emails=False
        )
        logger.info("Notify ops@example.com about token=xyz123")
        memory_handler.flush()
        output = stream.getvalue()

        assert "ops@example.com" in output
        assert f"token={REDACTED}" in output
        assert "xyz123" not in output

    def test_filter_direct_call_returns_true_on_malformed_args(self) -> None:
        filt = SecretRedactingFilter()
        record = logging.LogRecord(
            name="test.malformed",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Broken format %s %s with password=abc",
            args=("rtsp://u:p@host/stream",),  # too few args for %s %s
            exc_info=None,
        )
        assert filt.filter(record) is True
        assert f"password={REDACTED}" in record.msg
        assert record.args == (f"rtsp://{REDACTED}@host/stream",)
