"""Standalone end-to-end event, webhook, and SSE streaming integration tests.

Strictly isolated against ``main`` + Python stdlib:
- Zero external network calls (binds ``http.server.ThreadingHTTPServer`` to ``127.0.0.1:0``).
- Zero YOLO weights, zero OpenCV, zero Flask, zero PyYAML.
- Uses real ``SmartSignalController`` state transitions and temporary ``core.db.Database`` instances.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import Database  # noqa: E402
from signal_control.smart_signal import SmartSignalController  # noqa: E402

# ---------------------------------------------------------------------------
# Self-contained HMAC-SHA256 signing & constant-time verification helpers
# ---------------------------------------------------------------------------

SIGNATURE_PREFIX = "sha256="
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


def sign_payload(secret: bytes, timestamp: str, body: bytes) -> str:
    """Compute an HMAC-SHA256 signature over ``<timestamp>.<body>``."""
    signed_input = timestamp.encode("utf-8") + b"." + body
    digest = hmac.new(secret, signed_input, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def verify_signature(secret: bytes, timestamp: str, body: bytes, signature_header: str) -> bool:
    """Verify an HMAC-SHA256 webhook signature using constant-time comparison."""
    if not signature_header or not signature_header.startswith(SIGNATURE_PREFIX):
        return False
    expected = sign_payload(secret, timestamp, body)
    return hmac.compare_digest(expected, signature_header)


def _direct_opener() -> urllib.request.OpenerDirector:
    """Return an opener that bypasses any environment HTTP proxies for localhost calls."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------------------
# Self-contained Webhook Dispatcher with retry + dead-letter queue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeliveryResult:
    delivered: bool
    attempts: int
    status_code: int | None
    delivery_id: str
    error: str = ""


@dataclass(frozen=True)
class DeadLetterEntry:
    delivery_id: str
    event_type: str
    payload: dict[str, Any]
    attempts: int
    status_code: int | None
    error: str
    captured_at: str


class WebhookDispatcher:
    """Deliver signed JSON events over HTTP with retry and dead-letter capture."""

    def __init__(
        self,
        url: str,
        secret: bytes,
        *,
        max_attempts: int = 3,
        base_backoff: float = 0.01,
        timeout: float = 3.0,
    ) -> None:
        self.url = url
        self.secret = secret
        self.max_attempts = max(1, int(max_attempts))
        self.base_backoff = float(base_backoff)
        self.timeout = float(timeout)
        self._opener = _direct_opener()
        self._lock = threading.Lock()
        self.dead_letters: list[DeadLetterEntry] = []

    def dispatch(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        delivery_id: str | None = None,
    ) -> DeliveryResult:
        delivery_id = delivery_id or uuid.uuid4().hex
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        last_status: int | None = None
        last_error = ""

        for attempt in range(1, self.max_attempts + 1):
            timestamp = str(int(time.time()))
            signature = sign_payload(self.secret, timestamp, body)
            req = urllib.request.Request(
                self.url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-Traffic-Event": event_type,
                    "X-Traffic-Delivery-Id": delivery_id,
                    "X-Traffic-Timestamp": timestamp,
                    "X-Traffic-Signature-256": signature,
                },
            )
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    status = int(resp.status)
                    resp.read()
                    if 200 <= status < 300:
                        return DeliveryResult(
                            delivered=True,
                            attempts=attempt,
                            status_code=status,
                            delivery_id=delivery_id,
                        )
                    last_status = status
                    last_error = f"unexpected status {status}"
            except urllib.error.HTTPError as exc:
                last_status = int(exc.code)
                last_error = f"HTTP {exc.code}"
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                exc.read()
                exc.close()
                if last_status not in RETRYABLE_HTTP_STATUSES or attempt == self.max_attempts:
                    break
                delay = self._compute_delay(attempt, retry_after)
                if delay > 0:
                    time.sleep(delay)
                continue
            except urllib.error.URLError as exc:
                last_status = None
                last_error = str(exc.reason)
                if attempt == self.max_attempts:
                    break
                time.sleep(self.base_backoff * (2 ** (attempt - 1)))
                continue

            if attempt < self.max_attempts:
                time.sleep(self.base_backoff * (2 ** (attempt - 1)))

        entry = DeadLetterEntry(
            delivery_id=delivery_id,
            event_type=event_type,
            payload=dict(payload),
            attempts=attempt,
            status_code=last_status,
            error=last_error,
            captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        with self._lock:
            self.dead_letters.append(entry)
        return DeliveryResult(
            delivered=False,
            attempts=attempt,
            status_code=last_status,
            delivery_id=delivery_id,
            error=last_error,
        )

    def _compute_delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return min(0.05, max(0.0, float(retry_after)))
            except ValueError:
                pass
        return self.base_backoff * (2 ** (attempt - 1))


# ---------------------------------------------------------------------------
# Localhost ThreadingHTTPServer helpers (Webhook receiver + SSE server)
# ---------------------------------------------------------------------------


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@dataclass
class _WebhookRecord:
    event_type: str
    delivery_id: str
    timestamp: str
    signature: str
    payload: dict[str, Any]
    status_returned: int


@dataclass
class _WebhookServerState:
    secret: bytes
    scripted_statuses: list[int] = field(default_factory=list)
    default_status: int = 200
    lock: threading.Lock = field(default_factory=threading.Lock)
    verified_events: list[_WebhookRecord] = field(default_factory=list)
    rejected_requests: list[dict[str, Any]] = field(default_factory=list)
    all_requests: list[dict[str, Any]] = field(default_factory=list)

    def next_status(self) -> int:
        with self.lock:
            if self.scripted_statuses:
                return self.scripted_statuses.pop(0)
            return self.default_status


class _LocalWebhookServer:
    """In-process localhost webhook receiver bound to ``127.0.0.1:0``."""

    def __init__(
        self,
        secret: bytes,
        *,
        scripted_statuses: list[int] | None = None,
        default_status: int = 200,
    ) -> None:
        self.state = _WebhookServerState(
            secret=secret,
            scripted_statuses=list(scripted_statuses or []),
            default_status=default_status,
        )
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                event_type = self.headers.get("X-Traffic-Event", "")
                delivery_id = self.headers.get("X-Traffic-Delivery-Id", "")
                timestamp = self.headers.get("X-Traffic-Timestamp", "")
                signature = self.headers.get("X-Traffic-Signature-256", "")

                sig_ok = verify_signature(state.secret, timestamp, raw_body, signature)
                with state.lock:
                    state.all_requests.append(
                        {
                            "path": self.path,
                            "event_type": event_type,
                            "delivery_id": delivery_id,
                            "timestamp": timestamp,
                            "signature_valid": sig_ok,
                            "body": raw_body,
                        }
                    )

                if not sig_ok:
                    with state.lock:
                        state.rejected_requests.append(
                            {
                                "delivery_id": delivery_id,
                                "event_type": event_type,
                                "timestamp": timestamp,
                                "signature": signature,
                            }
                        )
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"invalid signature"}')
                    return

                status = state.next_status()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if status == 429:
                    self.send_header("Retry-After", "0")
                self.end_headers()

                if 200 <= status < 300:
                    decoded = json.loads(raw_body.decode("utf-8"))
                    with state.lock:
                        state.verified_events.append(
                            _WebhookRecord(
                                event_type=event_type,
                                delivery_id=delivery_id,
                                timestamp=timestamp,
                                signature=signature,
                                payload=decoded,
                                status_returned=status,
                            )
                        )
                    self.wfile.write(b'{"status":"accepted"}')
                else:
                    self.wfile.write(json.dumps({"error": f"simulated {status}"}).encode("utf-8"))

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.url = f"http://{host}:{port}/webhooks/events"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> _LocalWebhookServer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# SSE wire-format framing, parsing, and localhost ThreadingHTTPServer
# ---------------------------------------------------------------------------


def format_sse_event(
    event_id: int | str,
    event_type: str,
    payload: dict[str, Any],
    *,
    multiline: bool = True,
) -> bytes:
    """Format a single Server-Sent Event frame with ``id:``, ``event:``, and ``data:``."""
    encoded = json.dumps(payload, indent=2, sort_keys=True) if multiline else json.dumps(payload, sort_keys=True)
    lines = [f"id: {event_id}", f"event: {event_type}"]
    for data_line in encoded.splitlines():
        lines.append(f"data: {data_line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def parse_sse_stream(lines: Iterable[str]) -> list[dict[str, Any]]:
    """Parse an SSE text stream into structured event dictionaries."""
    events: list[dict[str, Any]] = []
    current_id: str | None = None
    current_event: str | None = None
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_id, current_event, data_lines
        if data_lines:
            raw_data = "\n".join(data_lines)
            events.append(
                {
                    "id": current_id,
                    "event": current_event or "message",
                    "raw_data": raw_data,
                    "data": json.loads(raw_data),
                }
            )
        current_id = None
        current_event = None
        data_lines = []

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            # SSE comment / keep-alive line
            continue
        field_name, sep, value = line.partition(":")
        if not sep:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field_name == "id":
            current_id = value
        elif field_name == "event":
            current_event = value
        elif field_name == "data":
            data_lines.append(value)

    _flush()
    return events


class _LocalSSEServer:
    """In-process localhost SSE server bound to ``127.0.0.1:0`` supporting ``Last-Event-ID``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[tuple[int, str, dict[str, Any]]] = []
        self._next_id = 1
        self.received_last_event_ids: list[str | None] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path != "/events/stream":
                    self.send_response(404)
                    self.end_headers()
                    return

                last_event_id_hdr = self.headers.get("Last-Event-ID")
                with server_ref._lock:
                    server_ref.received_last_event_ids.append(last_event_id_hdr)
                    after_id = int(last_event_id_hdr) if last_event_id_hdr and last_event_id_hdr.isdigit() else 0
                    pending = [ev for ev in server_ref._events if ev[0] > after_id]

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                # Emit an SSE keep-alive comment before events to verify comment handling.
                self.wfile.write(b": stream-open\n\n")
                for event_id, event_type, payload in pending:
                    self.wfile.write(format_sse_event(event_id, event_type, payload, multiline=True))
                self.wfile.flush()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.url = f"http://{host}:{port}/events/stream"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    def publish(self, event_type: str, payload: dict[str, Any]) -> int:
        with self._lock:
            event_id = self._next_id
            self._next_id += 1
            self._events.append((event_id, event_type, payload))
            return event_id

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> _LocalSSEServer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Signal controller factory & event payload builder
# ---------------------------------------------------------------------------


def _make_controller(on_change=None, **signal_overrides: Any) -> SmartSignalController:
    config = {
        "lanes": {
            "north": {"name": "north", "region": [[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]},
            "east": {"name": "east", "region": [[0.5, 0], [1, 0], [1, 0.5], [0.5, 0.5]]},
            "south": {"name": "south", "region": [[0.5, 0.5], [1, 0.5], [1, 1], [0.5, 1]]},
            "west": {"name": "west", "region": [[0, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]]},
        },
        "signal": {
            "min_green": 8,
            "max_green": 30,
            "yellow": 3,
            "all_red": 1,
            "adaptive": True,
            **signal_overrides,
        },
    }
    return SmartSignalController(config, on_change=on_change)


def _build_signal_event_payload(
    *,
    sequence: int,
    lane: str,
    previous_state: str,
    new_state: str,
    reason: str,
    duration: float | None,
) -> tuple[str, dict[str, Any]]:
    is_emergency = reason.startswith("emergency") or reason == "manual override"
    event_type = "signal.emergency_preemption" if is_emergency else "signal.transition"
    payload = {
        "schema_version": 1,
        "sequence": sequence,
        "event_type": event_type,
        "lane_id": lane,
        "previous_state": previous_state,
        "new_state": new_state,
        "reason": reason,
        "duration": duration,
        "emitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return event_type, payload


# ---------------------------------------------------------------------------
# End-to-End Integration Tests
# ---------------------------------------------------------------------------


def test_signal_transitions_and_emergency_preemption_signed_webhook_e2e(tmp_path: Path) -> None:
    """Signal transitions and emergency preemptions emit HMAC-SHA256 signed webhooks verified over localhost HTTP."""
    secret = b"e2e-webhook-signing-secret-2026"
    db = Database(tmp_path / "signals_e2e.db")
    delivery_results: list[DeliveryResult] = []
    seq_counter = 0

    try:
        with _LocalWebhookServer(secret) as server:
            dispatcher = WebhookDispatcher(server.url, secret, max_attempts=2)

            def on_signal_change(
                lane: str,
                previous: str,
                new: str,
                reason: str,
                duration: float | None,
            ) -> None:
                nonlocal seq_counter
                seq_counter += 1
                db.log_signal_event(
                    lane,
                    new,
                    previous_state=previous,
                    reason=reason,
                    duration=duration,
                )
                event_type, payload = _build_signal_event_payload(
                    sequence=seq_counter,
                    lane=lane,
                    previous_state=previous,
                    new_state=new,
                    reason=reason,
                    duration=duration,
                )
                delivery_results.append(dispatcher.dispatch(event_type, payload))

            controller = _make_controller(on_change=on_signal_change, min_green=8, yellow=3, all_red=1)

            # 1. Full adaptive phase cycle: RED -> GREEN (north) -> YELLOW -> ALL_RED -> GREEN (east)
            controller.update({"lane_counts": {"north": 10, "east": 4, "south": 1, "west": 0}}, now=1000.0)
            controller.update({"lane_counts": {"north": 2, "east": 5, "south": 1, "west": 0}}, now=1008.0)
            controller.update(now=1011.0)
            controller.update(now=1012.0)

            # 2. Emergency vehicle preemption on west lane, then operator clear back to adaptive cycle
            controller.handle_emergency_vehicle("west", "AMBULANCE", duration=15.0, now=1015.0)
            status_emergency = controller.get_signal_status(now=1016.0)
            assert status_emergency["emergency"] is True
            assert status_emergency["emergency_lane"] == "west"

            controller.clear_emergency(now=1020.0)
            controller.update(now=1023.0)
            controller.update(now=1024.0)

            # Every emitted transition was delivered and passed constant-time HMAC verification.
            assert len(delivery_results) >= 6
            assert all(r.delivered and r.status_code == 200 and r.attempts == 1 for r in delivery_results)
            assert dispatcher.dead_letters == []
            assert server.state.rejected_requests == []
            assert len(server.state.verified_events) == len(delivery_results)

            event_types = [rec.event_type for rec in server.state.verified_events]
            assert "signal.transition" in event_types
            assert "signal.emergency_preemption" in event_types

            preemption_events = [
                rec.payload
                for rec in server.state.verified_events
                if rec.event_type == "signal.emergency_preemption" and rec.payload["new_state"] == "GREEN"
            ]
            assert len(preemption_events) == 1
            assert preemption_events[0]["lane_id"] == "west"
            assert preemption_events[0]["reason"] == "emergency: AMBULANCE"

            # Verify sequence ordering and parity with SQLite persistence.
            sequences = [rec.payload["sequence"] for rec in server.state.verified_events]
            assert sequences == list(range(1, len(delivery_results) + 1))

            db_signals = list(reversed(db.recent_signals(limit=100)))
            assert len(db_signals) == len(server.state.verified_events)
            for db_row, webhook_rec in zip(db_signals, server.state.verified_events, strict=True):
                assert db_row["lane_id"] == webhook_rec.payload["lane_id"]
                assert db_row["previous_state"] == webhook_rec.payload["previous_state"]
                assert db_row["new_state"] == webhook_rec.payload["new_state"]
                assert db_row["reason"] == webhook_rec.payload["reason"]
    finally:
        db.close()


def test_webhook_hmac_signature_tamper_detection() -> None:
    """Server-side constant-time HMAC verification rejects body tampering, timestamp tampering, and wrong secrets."""
    secret = b"tamper-test-secret"
    opener = _direct_opener()

    with _LocalWebhookServer(secret) as server:
        authentic_payload = {
            "event_type": "signal.emergency_preemption",
            "lane_id": "north",
            "previous_state": "RED",
            "new_state": "GREEN",
            "reason": "emergency: FIRE_TRUCK",
        }
        authentic_body = json.dumps(authentic_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        timestamp = str(int(time.time()))
        valid_sig = sign_payload(secret, timestamp, authentic_body)

        def _post(body: bytes, ts: str, sig: str, delivery_id: str) -> int:
            req = urllib.request.Request(
                server.url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Traffic-Event": "signal.emergency_preemption",
                    "X-Traffic-Delivery-Id": delivery_id,
                    "X-Traffic-Timestamp": ts,
                    "X-Traffic-Signature-256": sig,
                },
            )
            try:
                with opener.open(req, timeout=3.0) as resp:
                    resp.read()
                    return int(resp.status)
            except urllib.error.HTTPError as exc:
                exc.read()
                exc.close()
                return int(exc.code)

        # 1. Authentic request succeeds
        assert _post(authentic_body, timestamp, valid_sig, "dlv-authentic") == 200

        # 2. Tampered body with original signature is rejected (401)
        tampered_body = authentic_body.replace(b'"north"', b'"south"')
        assert tampered_body != authentic_body
        assert _post(tampered_body, timestamp, valid_sig, "dlv-tampered-body") == 401

        # 3. Tampered timestamp with original signature is rejected (401)
        tampered_ts = str(int(timestamp) + 60)
        assert _post(authentic_body, tampered_ts, valid_sig, "dlv-tampered-ts") == 401

        # 4. Signature computed with wrong secret is rejected (401)
        wrong_sig = sign_payload(b"wrong-secret", timestamp, authentic_body)
        assert _post(authentic_body, timestamp, wrong_sig, "dlv-wrong-secret") == 401

        assert len(server.state.verified_events) == 1
        assert server.state.verified_events[0].delivery_id == "dlv-authentic"
        assert [r["delivery_id"] for r in server.state.rejected_requests] == [
            "dlv-tampered-body",
            "dlv-tampered-ts",
            "dlv-wrong-secret",
        ]


def test_webhook_transient_503_429_retry_recovery() -> None:
    """Transient 503 and 429 responses trigger retries with consistent delivery ID and recover cleanly on 200."""
    secret = b"retry-recovery-secret"
    with _LocalWebhookServer(secret, scripted_statuses=[503, 429, 200]) as server:
        dispatcher = WebhookDispatcher(server.url, secret, max_attempts=4, base_backoff=0.005)
        payload = {
            "event_type": "signal.transition",
            "lane_id": "east",
            "previous_state": "GREEN",
            "new_state": "YELLOW",
            "reason": "green expired",
        }
        result = dispatcher.dispatch("signal.transition", payload, delivery_id="dlv-retry-001")

        assert result.delivered is True
        assert result.status_code == 200
        assert result.attempts == 3
        assert result.delivery_id == "dlv-retry-001"
        assert dispatcher.dead_letters == []

        # Server received all 3 attempts with valid signatures and identical delivery ID.
        assert len(server.state.all_requests) == 3
        assert all(req["signature_valid"] is True for req in server.state.all_requests)
        assert {req["delivery_id"] for req in server.state.all_requests} == {"dlv-retry-001"}
        assert len(server.state.verified_events) == 1
        assert server.state.verified_events[0].payload == payload


def test_webhook_persistent_500_dead_letter_capture() -> None:
    """Persistent 500 responses exhaust retries, capture the event in the dead-letter queue, and support replay."""
    secret = b"dead-letter-secret"
    with _LocalWebhookServer(secret, default_status=500) as server:
        dispatcher = WebhookDispatcher(server.url, secret, max_attempts=3, base_backoff=0.005)
        payload = {
            "event_type": "signal.emergency_preemption",
            "lane_id": "south",
            "previous_state": "RED",
            "new_state": "GREEN",
            "reason": "emergency: AMBULANCE",
        }
        result = dispatcher.dispatch("signal.emergency_preemption", payload, delivery_id="dlv-fail-500")

        assert result.delivered is False
        assert result.attempts == 3
        assert result.status_code == 500
        assert len(server.state.all_requests) == 3
        assert server.state.verified_events == []

        assert len(dispatcher.dead_letters) == 1
        dlq_entry = dispatcher.dead_letters[0]
        assert dlq_entry.delivery_id == "dlv-fail-500"
        assert dlq_entry.event_type == "signal.emergency_preemption"
        assert dlq_entry.payload == payload
        assert dlq_entry.attempts == 3
        assert dlq_entry.status_code == 500
        assert "500" in dlq_entry.error

        # Once the downstream endpoint recovers, replaying the dead-lettered payload succeeds.
        with server.state.lock:
            server.state.default_status = 200
        replay = dispatcher.dispatch(
            dlq_entry.event_type,
            dlq_entry.payload,
            delivery_id=f"{dlq_entry.delivery_id}-replay",
        )
        assert replay.delivered is True
        assert replay.status_code == 200
        assert replay.attempts == 1
        assert len(server.state.verified_events) == 1
        assert server.state.verified_events[0].payload == payload


def test_sse_wire_format_round_trip_and_last_event_id_reconnect() -> None:
    """SSE live traffic snapshots round-trip multi-line JSON data and preserve strict Last-Event-ID ordering."""
    controller = _make_controller(min_green=8, yellow=3, all_red=1)
    opener = _direct_opener()

    def _snapshot(counts: dict[str, int], now: float) -> dict[str, Any]:
        controller.update({"lane_counts": counts}, now=now)
        status = controller.get_signal_status(now=now)
        return {
            "green_lane": status["green_lane"],
            "phase": status["phase"],
            "emergency": status["emergency"],
            "lane_counts": counts,
            "signals": status["signals"],
        }

    def _fetch_sse(url: str, *, last_event_id: str | None = None) -> tuple[str, list[dict[str, Any]]]:
        headers = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = last_event_id
        req = urllib.request.Request(url, headers=headers, method="GET")
        with opener.open(req, timeout=3.0) as resp:
            assert resp.status == 200
            content_type = resp.headers.get("Content-Type", "")
            raw_text = resp.read().decode("utf-8")
        return content_type, parse_sse_stream(raw_text.splitlines())

    with _LocalSSEServer() as sse_server:
        snap1 = _snapshot({"north": 8, "east": 2, "south": 1, "west": 0}, now=2000.0)
        snap2 = _snapshot({"north": 2, "east": 6, "south": 1, "west": 0}, now=2008.0)
        snap3 = _snapshot({"north": 2, "east": 6, "south": 1, "west": 0}, now=2011.0)

        id1 = sse_server.publish("traffic.snapshot", snap1)
        id2 = sse_server.publish("traffic.snapshot", snap2)
        id3 = sse_server.publish("traffic.snapshot", snap3)
        assert [id1, id2, id3] == [1, 2, 3]

        # Initial client connects without Last-Event-ID and receives events 1..3.
        content_type, batch1 = _fetch_sse(sse_server.url)
        assert content_type.startswith("text/event-stream")
        assert len(batch1) == 3
        assert [int(ev["id"]) for ev in batch1] == [1, 2, 3]
        assert [ev["event"] for ev in batch1] == ["traffic.snapshot"] * 3
        # Confirm multi-line JSON framing was exercised and parsed back identically.
        assert all("\n" in ev["raw_data"] for ev in batch1)
        assert [ev["data"] for ev in batch1] == [snap1, snap2, snap3]

        # Publish additional events including an emergency preemption snapshot.
        snap4 = _snapshot({"north": 1, "east": 7, "south": 0, "west": 0}, now=2012.0)
        controller.handle_emergency_vehicle("south", "AMBULANCE", duration=20.0, now=2014.0)
        status5 = controller.get_signal_status(now=2015.0)
        snap5 = {
            "green_lane": status5["green_lane"],
            "phase": status5["phase"],
            "emergency": status5["emergency"],
            "emergency_lane": status5["emergency_lane"],
            "lane_counts": {"north": 1, "east": 7, "south": 3, "west": 0},
            "signals": status5["signals"],
        }
        id4 = sse_server.publish("traffic.snapshot", snap4)
        id5 = sse_server.publish("traffic.emergency", snap5)
        assert [id4, id5] == [4, 5]

        # Reconnecting client sends Last-Event-ID: 3 and receives strictly events 4 and 5 in order.
        _, batch2 = _fetch_sse(sse_server.url, last_event_id=batch1[-1]["id"])
        assert [int(ev["id"]) for ev in batch2] == [4, 5]
        assert [ev["event"] for ev in batch2] == ["traffic.snapshot", "traffic.emergency"]
        assert [ev["data"] for ev in batch2] == [snap4, snap5]
        assert batch2[1]["data"]["emergency"] is True
        assert batch2[1]["data"]["emergency_lane"] == "south"

        # Reconnecting with the latest ID returns zero duplicate events.
        _, batch3 = _fetch_sse(sse_server.url, last_event_id=batch2[-1]["id"])
        assert batch3 == []
        assert sse_server.received_last_event_ids == [None, "3", "5"]


def test_db_concurrent_violations_signals_audit_correlation(tmp_path: Path) -> None:
    """Concurrent writes across violations, signal_events, and audit_log persist cleanly and correlate chronologically."""
    db = Database(tmp_path / "concurrent_correlation.db", summary_cache_ttl=0.0)
    errors: list[BaseException] = []
    incidents = 12
    barrier = threading.Barrier(4)

    try:
        def write_signals() -> None:
            try:
                barrier.wait(timeout=5.0)
                lanes = ["north", "east", "south", "west"]
                for i in range(incidents):
                    lane = lanes[i % len(lanes)]
                    corr_id = f"inc-{i:03d}"
                    db.log_signal_event(
                        lane,
                        "GREEN",
                        previous_state="RED",
                        reason=f"adaptive:{corr_id}",
                        duration=8.0,
                    )
                    db.log_signal_event(
                        lane,
                        "YELLOW",
                        previous_state="GREEN",
                        reason=f"expired:{corr_id}",
                        duration=3.0,
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def write_violations() -> None:
            try:
                barrier.wait(timeout=5.0)
                lanes = ["north", "east", "south", "west"]
                for i in range(incidents):
                    lane = lanes[i % len(lanes)]
                    corr_id = f"inc-{i:03d}"
                    vtype = "RED_LIGHT" if i % 2 == 0 else "FOOTPATH"
                    db.log_violation(
                        vtype,
                        lane_id=lane,
                        vehicle_class="car",
                        confidence=0.88,
                        bbox=[10, 20, 110, 140],
                        details={"correlation_id": corr_id, "seq": i},
                        snapshot=f"/tmp/{corr_id}.jpg",
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def write_audit() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(incidents):
                    corr_id = f"inc-{i:03d}"
                    db.audit(
                        "operator",
                        "operator",
                        "event_dispatched",
                        detail=f"correlation_id={corr_id} status=200",
                        ip="127.0.0.1",
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def concurrent_reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(25):
                    s = db.summary(24)
                    assert s["window_hours"] == 24
                    assert isinstance(db.recent_violations(limit=20), list)
                    assert isinstance(db.recent_signals(limit=20), list)
                    assert isinstance(db.recent_audit(limit=20), list)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=write_signals),
            threading.Thread(target=write_violations),
            threading.Thread(target=write_audit),
            threading.Thread(target=concurrent_reader),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            assert not t.is_alive(), "worker thread timed out"

        assert errors == []

        # Verify zero lost writes across all three tables.
        violations = db.recent_violations(limit=100)
        signals = db.recent_signals(limit=100)
        audits = db.recent_audit(limit=100)

        assert len(violations) == incidents
        assert len(signals) == incidents * 2
        assert len(audits) == incidents

        summary = db.summary(24)
        assert summary["violations"] == incidents
        assert summary["signal_changes"] == incidents * 2
        assert summary["violations_by_type"] == {"RED_LIGHT": incidents // 2, "FOOTPATH": incidents // 2}

        # Verify reverse-chronological ordering returned by recent_* and valid UTC ISO-8601 timestamps.
        for rows in (violations, signals, audits):
            ids = [row["id"] for row in rows]
            assert ids == sorted(ids, reverse=True)
            parsed_ts = [datetime.fromisoformat(row["ts"]) for row in rows]
            assert all(ts.tzinfo is not None for ts in parsed_ts)
            # Chronological order (oldest -> newest) must have non-decreasing timestamps.
            oldest_first = list(reversed(parsed_ts))
            assert oldest_first == sorted(oldest_first)

        # Verify cross-table correlation across violations.details, signal_events.reason, and audit_log.detail.
        with db._connect() as conn:
            violation_corr_ids = {
                json.loads(r["details"])["correlation_id"]
                for r in conn.execute("SELECT details FROM violations").fetchall()
            }
        signal_corr_ids = {row["reason"].split(":", 1)[1] for row in signals}
        audit_corr_ids = {row["detail"].split("correlation_id=", 1)[1].split(" ", 1)[0] for row in audits}

        expected_corr_ids = {f"inc-{i:03d}" for i in range(incidents)}
        assert violation_corr_ids == expected_corr_ids
        assert signal_corr_ids == expected_corr_ids
        assert audit_corr_ids == expected_corr_ids

        # Build a merged chronological timeline across all three event tables.
        timeline = [
            *[(row["ts"], "violation", row["id"]) for row in violations],
            *[(row["ts"], "signal_event", row["id"]) for row in signals],
            *[(row["ts"], "audit_log", row["id"]) for row in audits],
        ]
        timeline_sorted = sorted(timeline, key=lambda item: (item[0], item[1], item[2]))
        assert len(timeline_sorted) == incidents * 4
        assert [item[0] for item in timeline_sorted] == sorted(item[0] for item in timeline_sorted)
    finally:
        db.close()
