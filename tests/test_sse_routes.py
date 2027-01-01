"""Unit and standalone Flask test-client tests for dashboard.sse_routes."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from flask import Flask

from core.db import Database
from dashboard.sse_routes import (
    default_snapshot_provider,
    format_sse_event,
    register_sse_routes,
    sse_bp,
)

API_KEY = "sse-test-api-key"


def _parse_sse_frames(body: str) -> list[dict[str, object]]:
    """Parse a raw SSE response body into structured frame dictionaries."""
    assert body.endswith("\n\n"), "SSE stream must terminate with a blank line"
    raw_frames = [chunk for chunk in body.split("\n\n") if chunk]
    parsed: list[dict[str, object]] = []
    for raw in raw_frames:
        frame: dict[str, object] = {}
        data_lines: list[str] = []
        for line in raw.split("\n"):
            field, sep, value = line.partition(":")
            assert sep == ":", f"Malformed SSE line: {line!r}"
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                data_lines.append(value)
            else:
                frame[field] = value
        frame["data_raw"] = "\n".join(data_lines)
        frame["data"] = json.loads(frame["data_raw"])
        parsed.append(frame)
    return parsed


def _make_app(*, snapshot_provider=None, api_key: str = API_KEY) -> Flask:
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="sse-test-secret",
        API_KEY=api_key,
    )
    register_sse_routes(app, snapshot_provider=snapshot_provider)
    return app


# ---------------------------------------------------------------------------
# format_sse_event unit tests
# ---------------------------------------------------------------------------


def test_format_sse_event_default_fields():
    frame = format_sse_event({"vehicles": 12, "lane": "north"})
    assert frame == 'event: telemetry\ndata: {"vehicles":12,"lane":"north"}\n\n'


def test_format_sse_event_all_fields_in_order():
    frame = format_sse_event(
        {"count": 3},
        event="signal",
        event_id=42,
        retry_ms=2500,
    )
    assert frame.splitlines() == [
        "id: 42",
        "event: signal",
        "retry: 2500",
        'data: {"count":3}',
        "",
    ]
    assert frame.endswith("\n\n")


def test_format_sse_event_zero_id_and_zero_retry_and_omitted_event():
    frame = format_sse_event({"ok": True}, event=None, event_id=0, retry_ms=0)
    assert frame == 'id: 0\nretry: 0\ndata: {"ok":true}\n\n'

    frame_empty_event = format_sse_event({"ok": True}, event="")
    assert frame_empty_event == 'data: {"ok":true}\n\n'


def test_format_sse_event_unicode_and_datetime_fallback():
    ts = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    frame = format_sse_event({"label": "junction-α", "ts": ts}, event_id="evt-1")
    frames = _parse_sse_frames(frame)
    assert len(frames) == 1
    assert frames[0]["id"] == "evt-1"
    assert frames[0]["event"] == "telemetry"
    assert frames[0]["data"] == {"label": "junction-α", "ts": str(ts)}


@pytest.mark.parametrize("bad_id", ["1\n2", "1\r2", "1\x002"])
def test_format_sse_event_rejects_control_chars_in_id(bad_id):
    with pytest.raises(ValueError, match="event_id"):
        format_sse_event({"ok": True}, event_id=bad_id)


@pytest.mark.parametrize("bad_event", ["telemetry\ninjected: 1", "bad\revent"])
def test_format_sse_event_rejects_newlines_in_event(bad_event):
    with pytest.raises(ValueError, match="event"):
        format_sse_event({"ok": True}, event=bad_event)


@pytest.mark.parametrize("bad_retry", [-1, True, False, "1000", 1.5])
def test_format_sse_event_rejects_invalid_retry(bad_retry):
    with pytest.raises(ValueError, match="retry_ms"):
        format_sse_event({"ok": True}, retry_ms=bad_retry)


def test_format_sse_event_rejects_non_string_event():
    with pytest.raises(TypeError, match="event"):
        format_sse_event({"ok": True}, event=123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Endpoint authentication & header tests
# ---------------------------------------------------------------------------


def test_stream_events_requires_authentication():
    app = _make_app()
    client = app.test_client()

    unauth = client.get("/api/v1/stream/events?max_events=1")
    assert unauth.status_code == 401
    assert unauth.json == {"error": "authentication required"}

    wrong_key = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": "wrong-key"},
    )
    assert wrong_key.status_code == 401
    assert wrong_key.json == {"error": "authentication required"}


def test_stream_events_headers_and_default_heartbeat():
    app = _make_app()
    client = app.test_client()

    resp = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "text/event-stream; charset=utf-8"
    assert resp.headers["Cache-Control"] == "no-cache, no-store"
    assert resp.headers["X-Accel-Buffering"] == "no"

    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert len(frames) == 1
    assert frames[0]["id"] == "1"
    assert frames[0]["event"] == "telemetry"
    assert frames[0]["retry"] == "1000"
    assert frames[0]["data"]["type"] == "heartbeat"
    assert frames[0]["data"]["status"] == "ok"
    assert "timestamp" in frames[0]["data"]


def test_stream_events_accepts_authenticated_session(tmp_path):
    db = Database(tmp_path / "sse_session.db")
    db.create_user("viewer1", "hash", "viewer")
    raw_sid = db.create_session("viewer1")

    class _DummySystem:
        def __init__(self, database):
            self.db = database

    app = _make_app(api_key="")
    app.extensions["traffic"] = {"system": _DummySystem(db)}
    client = app.test_client()

    assert client.get("/api/v1/stream/events?max_events=1").status_code == 401

    with client.session_transaction() as sess:
        sess["sid"] = raw_sid

    resp = client.get("/api/v1/stream/events?max_events=1")
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert len(frames) == 1
    assert frames[0]["id"] == "1"


# ---------------------------------------------------------------------------
# Multi-event streaming, max_events termination, Last-Event-ID continuation
# ---------------------------------------------------------------------------


def test_stream_events_multi_event_and_max_events_termination(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("dashboard.sse_routes.time.sleep", lambda s: sleeps.append(s))

    counter = {"n": 0}

    def provider():
        counter["n"] += 1
        return {"seq": counter["n"], "vehicles": counter["n"] * 5}

    app = _make_app(snapshot_provider=provider)
    client = app.test_client()

    resp = client.get(
        "/api/v1/stream/events?interval_ms=250&max_events=3",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert len(frames) == 3
    assert [f["id"] for f in frames] == ["1", "2", "3"]
    assert [f["event"] for f in frames] == ["telemetry", "telemetry", "telemetry"]
    assert frames[0]["retry"] == "250"
    assert "retry" not in frames[1]
    assert "retry" not in frames[2]
    assert [f["data"] for f in frames] == [
        {"seq": 1, "vehicles": 5},
        {"seq": 2, "vehicles": 10},
        {"seq": 3, "vehicles": 15},
    ]
    # Sleeps only between events (2 sleeps for 3 events), never after final event.
    assert sleeps == [0.25, 0.25]


def test_stream_events_last_event_id_header_and_query_continuation(monkeypatch):
    monkeypatch.setattr("dashboard.sse_routes.time.sleep", lambda _s: None)
    app = _make_app(snapshot_provider=lambda: {"status": "live"})
    client = app.test_client()

    # Header continuation
    resp_header = client.get(
        "/api/v1/stream/events?max_events=2",
        headers={"X-API-Key": API_KEY, "Last-Event-ID": "10"},
    )
    assert resp_header.status_code == 200
    frames_header = _parse_sse_frames(resp_header.get_data(as_text=True))
    assert [f["id"] for f in frames_header] == ["11", "12"]

    # Query param continuation
    resp_query = client.get(
        "/api/v1/stream/events?max_events=2&last_event_id=25",
        headers={"X-API-Key": API_KEY},
    )
    assert resp_query.status_code == 200
    frames_query = _parse_sse_frames(resp_query.get_data(as_text=True))
    assert [f["id"] for f in frames_query] == ["26", "27"]

    # Header takes precedence over query param when both are provided
    resp_both = client.get(
        "/api/v1/stream/events?max_events=1&last_event_id=99",
        headers={"X-API-Key": API_KEY, "Last-Event-ID": "40"},
    )
    assert resp_both.status_code == 200
    frames_both = _parse_sse_frames(resp_both.get_data(as_text=True))
    assert [f["id"] for f in frames_both] == ["41"]


# ---------------------------------------------------------------------------
# Query parameter & header validation (400 errors)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "interval_ms=99",
        "interval_ms=10001",
        "interval_ms=0",
        "interval_ms=-500",
        "interval_ms=abc",
        "interval_ms=100.5",
        "interval_ms=",
        "max_events=0",
        "max_events=-1",
        "max_events=1001",
        "max_events=many",
        "max_events=",
        "last_event_id=-1",
        "last_event_id=abc",
        "last_event_id=",
    ],
)
def test_stream_events_rejects_invalid_query_params(query):
    app = _make_app()
    client = app.test_client()

    resp = client.get(
        f"/api/v1/stream/events?{query}",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 400
    assert "error" in resp.json


@pytest.mark.parametrize("bad_header", ["abc", "-3", "1.5"])
def test_stream_events_rejects_invalid_last_event_id_header(bad_header):
    app = _make_app()
    client = app.test_client()

    resp = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": API_KEY, "Last-Event-ID": bad_header},
    )
    assert resp.status_code == 400
    assert "Last-Event-ID" in resp.json["error"]


# ---------------------------------------------------------------------------
# Registration & resilience edge cases
# ---------------------------------------------------------------------------


def test_register_sse_routes_is_idempotent_and_updates_provider():
    app = _make_app(snapshot_provider=lambda: {"v": 1})
    register_sse_routes(app, snapshot_provider=lambda: {"v": 2})

    client = app.test_client()
    resp = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert frames[0]["data"] == {"v": 2}


def test_direct_blueprint_registration_uses_default_heartbeat():
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="k", API_KEY=API_KEY)
    app.register_blueprint(sse_bp)

    client = app.test_client()
    resp = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert frames[0]["data"]["type"] == "heartbeat"
    assert default_snapshot_provider()["status"] == "ok"


def test_provider_exception_emits_error_sse_frame():
    def broken_provider():
        raise RuntimeError("sensor disconnected")

    app = _make_app(snapshot_provider=broken_provider)
    client = app.test_client()
    resp = client.get(
        "/api/v1/stream/events?max_events=1",
        headers={"X-API-Key": API_KEY},
    )
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.get_data(as_text=True))
    assert len(frames) == 1
    assert frames[0]["event"] == "error"
    assert frames[0]["data"]["error"] == "snapshot unavailable"
