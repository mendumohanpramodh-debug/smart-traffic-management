from __future__ import annotations

from datetime import datetime
import json
import logging
import re

import pytest

import core.logging_setup as logging_setup
from core.logging_setup import (
    JsonLogFormatter,
    get_request_id,
    reset_request_id,
    set_request_id,
    setup_logging,
)

UUID4_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


@pytest.fixture
def isolated_logging():
    """Preserve and restore root logging handlers and setup_logging state."""
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    old_configured = logging_setup._CONFIGURED
    logging_setup._CONFIGURED = False

    try:
        yield root, old_handlers
    finally:
        for handler in list(root.handlers):
            if handler not in old_handlers:
                root.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
        root.setLevel(old_level)
        logging_setup._CONFIGURED = old_configured


def test_json_log_formatter_basic_fields():
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="traffic.web",
        level=logging.INFO,
        pathname=__file__,
        lineno=42,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )

    line = formatter.format(record)
    assert "\n" not in line
    payload = json.loads(line)

    assert payload["level"] == "INFO"
    assert payload["logger"] == "traffic.web"
    assert payload["message"] == "hello world"
    assert "request_id" not in payload
    assert "exception" not in payload
    # Validate ISO-8601 UTC timestamp
    parsed_ts = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
    assert parsed_ts.tzinfo is not None


def test_json_log_formatter_includes_request_id_from_contextvar():
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="traffic.web",
        level=logging.WARNING,
        pathname=__file__,
        lineno=10,
        msg="correlated event",
        args=(),
        exc_info=None,
    )

    token = set_request_id("req-abc_123")
    try:
        payload = json.loads(formatter.format(record))
        assert payload["request_id"] == "req-abc_123"
    finally:
        reset_request_id(token)

    assert get_request_id() is None
    payload_after = json.loads(formatter.format(record))
    assert "request_id" not in payload_after


def test_json_log_formatter_includes_exception_single_line():
    formatter = JsonLogFormatter()
    try:
        raise RuntimeError("boom\nmultiline")
    except RuntimeError:
        import sys

        exc_info = sys.exc_info()

    record = logging.LogRecord(
        name="traffic.web",
        level=logging.ERROR,
        pathname=__file__,
        lineno=20,
        msg="request failed",
        args=(),
        exc_info=exc_info,
    )

    line = formatter.format(record)
    assert "\n" not in line
    payload = json.loads(line)
    assert payload["level"] == "ERROR"
    assert payload["message"] == "request failed"
    assert "RuntimeError: boom" in payload["exception"]
    assert "Traceback" in payload["exception"]


def test_json_log_formatter_ignores_empty_exc_info_tuple():
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="traffic.web",
        level=logging.ERROR,
        pathname=__file__,
        lineno=25,
        msg="no active exception",
        args=(),
        exc_info=(None, None, None),
    )

    payload = json.loads(formatter.format(record))
    assert "exception" not in payload


def test_setup_logging_defaults_to_human_readable_format(isolated_logging, tmp_path, monkeypatch):
    root, pre_existing = isolated_logging
    monkeypatch.delenv("TRAFFIC_LOG_FORMAT", raising=False)
    setup_logging(level="INFO", log_dir=tmp_path)

    added = [h for h in root.handlers if h not in pre_existing]
    assert len(added) == 2
    for handler in added:
        assert not isinstance(handler.formatter, JsonLogFormatter)

    log_text = (tmp_path / "traffic.log").read_text(encoding="utf-8")
    assert " | INFO    | traffic | logging initialised" in log_text


def test_setup_logging_json_format_via_env_var(isolated_logging, tmp_path, monkeypatch):
    root, pre_existing = isolated_logging
    monkeypatch.setenv("TRAFFIC_LOG_FORMAT", "json")
    setup_logging(level="INFO", log_dir=tmp_path)

    added = [h for h in root.handlers if h not in pre_existing]
    assert len(added) == 2
    for handler in added:
        assert isinstance(handler.formatter, JsonLogFormatter)

    lines = [line for line in (tmp_path / "traffic.log").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines
    entry = json.loads(lines[-1])
    assert entry["level"] == "INFO"
    assert entry["logger"] == "traffic"
    assert "logging initialised" in entry["message"]


def test_request_id_generated_and_echoed_on_response(client):
    first = client.get("/healthz")
    second = client.get("/healthz")

    assert first.status_code == 200
    assert second.status_code == 200
    first_id = first.headers.get("X-Request-ID")
    second_id = second.headers.get("X-Request-ID")
    assert first_id and UUID4_HEX_RE.fullmatch(first_id)
    assert second_id and UUID4_HEX_RE.fullmatch(second_id)
    assert first_id != second_id


@pytest.mark.parametrize(
    "valid_id",
    [
        "abc123",
        "req-123_XYZ",
        "A" * 64,
        "trace_0001-node-2",
    ],
)
def test_valid_incoming_request_id_is_echoed(client, valid_id):
    response = client.get("/healthz", headers={"X-Request-ID": valid_id})
    assert response.status_code == 200
    assert response.headers.get("X-Request-ID") == valid_id


@pytest.mark.parametrize(
    "invalid_id",
    [
        "",
        "   ",
        "a" * 65,
        "bad id with spaces",
        "req/with/slash",
        "req.with.dot",
        "<script>alert(1)</script>",
        "req;injected=1",
    ],
)
def test_invalid_incoming_request_id_is_replaced(client, invalid_id):
    response = client.get("/healthz", headers={"X-Request-ID": invalid_id})
    assert response.status_code == 200
    echoed = response.headers.get("X-Request-ID")
    assert echoed is not None
    assert echoed != invalid_id
    assert UUID4_HEX_RE.fullmatch(echoed)


@pytest.mark.parametrize(
    "raw_control_id",
    [
        "req\r\nX-Injected: evil",
        "req\nnewline",
        "valid-id\n",
    ],
)
def test_sanitize_request_id_rejects_control_characters(raw_control_id):
    from dashboard.app import _sanitize_request_id

    sanitized = _sanitize_request_id(raw_control_id)
    assert sanitized != raw_control_id
    assert UUID4_HEX_RE.fullmatch(sanitized)


def test_request_id_echoed_on_error_responses(client):
    unauth = client.get("/api/stats", headers={"X-Request-ID": "err-401_trace"})
    assert unauth.status_code == 401
    assert unauth.headers.get("X-Request-ID") == "err-401_trace"

    missing = client.get("/api/does-not-exist", headers={"X-Request-ID": "err-404_trace"})
    assert missing.status_code == 404
    assert missing.headers.get("X-Request-ID") == "err-404_trace"


def test_request_id_propagates_to_json_logs_and_resets_after_request(app, client):
    captured: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(self.format(record))

    handler = _CaptureHandler()
    handler.setFormatter(JsonLogFormatter())
    web_logger = logging.getLogger("traffic.web.test_trace")
    web_logger.addHandler(handler)
    web_logger.setLevel(logging.INFO)
    web_logger.propagate = False

    @app.route("/_test_trace_log")
    def _test_trace_log():
        web_logger.info("inside request handler")
        return {"ok": True}

    try:
        assert get_request_id() is None

        # Incoming valid request ID propagates to logs
        resp1 = client.get("/_test_trace_log", headers={"X-Request-ID": "trace-xyz_789"})
        assert resp1.status_code == 200
        assert resp1.headers["X-Request-ID"] == "trace-xyz_789"
        assert get_request_id() is None

        # Auto-generated request ID also propagates to logs
        resp2 = client.get("/_test_trace_log")
        assert resp2.status_code == 200
        gen_id = resp2.headers["X-Request-ID"]
        assert UUID4_HEX_RE.fullmatch(gen_id)
        assert get_request_id() is None

        # Log outside request has no request_id
        web_logger.info("outside request handler")

        assert len(captured) == 3
        first_log = json.loads(captured[0])
        second_log = json.loads(captured[1])
        third_log = json.loads(captured[2])

        assert first_log["message"] == "inside request handler"
        assert first_log["request_id"] == "trace-xyz_789"

        assert second_log["message"] == "inside request handler"
        assert second_log["request_id"] == gen_id

        assert third_log["message"] == "outside request handler"
        assert "request_id" not in third_log
    finally:
        web_logger.removeHandler(handler)
