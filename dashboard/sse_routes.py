"""Standalone Server-Sent Events (SSE) live telemetry streaming blueprint.

Exposes ``GET /api/v1/stream/events`` protected by :func:`core.security.api_auth`
and backed by a pluggable ``snapshot_provider`` callable.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from typing import Any

from flask import Blueprint, Flask, Response, current_app, jsonify, request

from core.db import utc_now
from core.security import api_auth

logger = logging.getLogger("traffic.sse")

DEFAULT_INTERVAL_MS = 1000
MIN_INTERVAL_MS = 100
MAX_INTERVAL_MS = 10000
MIN_MAX_EVENTS = 1
MAX_MAX_EVENTS = 1000
SSE_EXTENSION_KEY = "sse_stream"

SnapshotProvider = Callable[[], dict[str, Any]]

sse_bp = Blueprint("sse_stream", __name__, url_prefix="/api/v1/stream")


def default_snapshot_provider() -> dict[str, Any]:
    """Return a minimal heartbeat telemetry snapshot when no provider is configured."""
    return {
        "type": "heartbeat",
        "status": "ok",
        "timestamp": utc_now(),
    }


def format_sse_event(
    data: Any,
    *,
    event: str | None = "telemetry",
    event_id: int | str | None = None,
    retry_ms: int | None = None,
) -> str:
    """Format a payload into a strictly compliant Server-Sent Events frame.

    Emits ``id:``, ``event:``, ``retry:``, and ``data:`` JSON lines terminated
    by a blank line (``\\n\\n``).
    """
    lines: list[str] = []

    if event_id is not None:
        id_str = str(event_id)
        if "\n" in id_str or "\r" in id_str or "\x00" in id_str:
            raise ValueError("event_id must not contain CR, LF, or NUL characters")
        lines.append(f"id: {id_str}")

    if event is not None and event != "":
        if not isinstance(event, str):
            raise TypeError("event must be a string or None")
        if "\n" in event or "\r" in event:
            raise ValueError("event must not contain CR or LF characters")
        lines.append(f"event: {event}")

    if retry_ms is not None:
        if isinstance(retry_ms, bool) or not isinstance(retry_ms, int) or retry_ms < 0:
            raise ValueError("retry_ms must be a non-negative integer")
        lines.append(f"retry: {retry_ms}")

    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    for data_line in serialized.splitlines() or [""]:
        lines.append(f"data: {data_line}")

    return "\n".join(lines) + "\n\n"


def _parse_bounded_int(
    raw: str,
    *,
    name: str,
    minimum: int,
    maximum: int | None = None,
) -> tuple[int | None, str | None]:
    """Parse an integer query/header value and validate its inclusive bounds."""
    text = raw.strip()
    if not text:
        return None, f"{name} must be an integer"
    try:
        value = int(text)
    except ValueError:
        return None, f"{name} must be an integer"
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is not None:
            return None, f"{name} must be between {minimum} and {maximum}"
        return None, f"{name} must be >= {minimum}"
    return value, None


def _get_snapshot_provider(app: Flask) -> SnapshotProvider:
    ext = app.extensions.get(SSE_EXTENSION_KEY)
    if isinstance(ext, dict):
        provider = ext.get("snapshot_provider")
        if callable(provider):
            return provider
    return default_snapshot_provider


def register_sse_routes(
    app: Flask,
    *,
    snapshot_provider: SnapshotProvider | None = None,
) -> Flask:
    """Register the SSE telemetry blueprint on ``app`` with an optional snapshot provider."""
    if snapshot_provider is not None and not callable(snapshot_provider):
        raise TypeError("snapshot_provider must be callable or None")

    app.extensions[SSE_EXTENSION_KEY] = {
        "snapshot_provider": snapshot_provider,
    }
    if sse_bp.name not in app.blueprints:
        app.register_blueprint(sse_bp)
    return app


@sse_bp.route("/events", methods=["GET"])
@api_auth
def stream_events():
    """Stream live telemetry snapshots as Server-Sent Events."""
    raw_interval = request.args.get("interval_ms")
    if raw_interval is None:
        interval_ms = DEFAULT_INTERVAL_MS
    else:
        interval_ms, err = _parse_bounded_int(
            raw_interval,
            name="interval_ms",
            minimum=MIN_INTERVAL_MS,
            maximum=MAX_INTERVAL_MS,
        )
        if err is not None:
            return jsonify({"error": err}), 400

    raw_max_events = request.args.get("max_events")
    if raw_max_events is None:
        max_events: int | None = None
    else:
        max_events, err = _parse_bounded_int(
            raw_max_events,
            name="max_events",
            minimum=MIN_MAX_EVENTS,
            maximum=MAX_MAX_EVENTS,
        )
        if err is not None:
            return jsonify({"error": err}), 400

    header_last_id = request.headers.get("Last-Event-ID")
    query_last_id = request.args.get("last_event_id")
    raw_last_id: str | None = None
    last_id_source = "Last-Event-ID"
    if header_last_id is not None and header_last_id.strip() != "":
        raw_last_id = header_last_id
        last_id_source = "Last-Event-ID"
    elif query_last_id is not None:
        raw_last_id = query_last_id
        last_id_source = "last_event_id"

    if raw_last_id is None:
        next_event_id = 1
    else:
        last_id, err = _parse_bounded_int(
            raw_last_id,
            name=last_id_source,
            minimum=0,
        )
        if err is not None:
            return jsonify({"error": err}), 400
        assert last_id is not None
        next_event_id = last_id + 1

    provider = _get_snapshot_provider(current_app._get_current_object())
    assert interval_ms is not None
    sleep_seconds = interval_ms / 1000.0

    def _event_stream() -> Iterator[str]:
        emitted = 0
        current_id = next_event_id
        while max_events is None or emitted < max_events:
            retry = interval_ms if emitted == 0 else None
            try:
                payload = provider()
                frame = format_sse_event(
                    payload,
                    event="telemetry",
                    event_id=current_id,
                    retry_ms=retry,
                )
            except Exception as exc:
                logger.warning("SSE snapshot provider failed: %s", exc)
                frame = format_sse_event(
                    {"error": "snapshot unavailable", "timestamp": utc_now()},
                    event="error",
                    event_id=current_id,
                    retry_ms=retry,
                )
            yield frame
            emitted += 1
            current_id += 1
            if max_events is not None and emitted >= max_events:
                break
            time.sleep(sleep_seconds)

    headers = {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-store",
        "X-Accel-Buffering": "no",
    }
    return Response(_event_stream(), status=200, mimetype="text/event-stream", headers=headers)
