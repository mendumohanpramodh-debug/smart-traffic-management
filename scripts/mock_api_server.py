"""Standalone stdlib-only mock HTTP API server for Smart Traffic Management.

Provides a deterministic, thread-safe in-memory API sandbox for frontend, CLI,
and SDK integration testing without requiring YOLO weights, OpenCV, PyYAML,
Flask, or SQLite.

Usage:
    python3 scripts/mock_api_server.py --host 127.0.0.1 --port 5050
    python3 scripts/mock_api_server.py --port 5050 --api-key dev-secret
"""

from __future__ import annotations

import argparse
import hmac
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

VALID_LANES: tuple[str, ...] = ("lane_1", "lane_2", "lane_3", "lane_4")
DEFAULT_COUNTDOWN_SECONDS: int = 30
MIN_DURATION_SECONDS: int = 5
MAX_DURATION_SECONDS: int = 300
MAX_REQUEST_BODY_BYTES: int = 64 * 1024


class MockTrafficState:
    """Thread-safe deterministic in-memory state for the mock traffic API."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at: float = time.monotonic()
        self._lane_counts: dict[str, int] = {
            "lane_1": 14,
            "lane_2": 8,
            "lane_3": 5,
            "lane_4": 11,
        }
        self._fps: float = 24.5
        self._congestion_level: str = "MODERATE"
        self._active_green_lane: str = "lane_1"
        self._remaining_seconds: int = DEFAULT_COUNTDOWN_SECONDS
        self._override_count: int = 0
        self._last_override_reason: str | None = None
        self._violations: list[dict[str, Any]] = [
            {
                "id": "vio-001",
                "lane": "lane_1",
                "type": "red_light",
                "vehicle_type": "car",
                "speed_kmh": 54.2,
                "timestamp": "2026-01-15T08:15:00Z",
                "confidence": 0.94,
            },
            {
                "id": "vio-002",
                "lane": "lane_2",
                "type": "footpath",
                "vehicle_type": "motorcycle",
                "speed_kmh": 31.8,
                "timestamp": "2026-01-15T08:16:12Z",
                "confidence": 0.89,
            },
            {
                "id": "vio-003",
                "lane": "lane_3",
                "type": "red_light",
                "vehicle_type": "truck",
                "speed_kmh": 42.0,
                "timestamp": "2026-01-15T08:17:45Z",
                "confidence": 0.91,
            },
            {
                "id": "vio-004",
                "lane": "lane_1",
                "type": "red_light",
                "vehicle_type": "bus",
                "speed_kmh": 38.5,
                "timestamp": "2026-01-15T08:19:03Z",
                "confidence": 0.96,
            },
            {
                "id": "vio-005",
                "lane": "lane_4",
                "type": "footpath",
                "vehicle_type": "motorcycle",
                "speed_kmh": 29.4,
                "timestamp": "2026-01-15T08:20:30Z",
                "confidence": 0.87,
            },
        ]

    def health(self) -> dict[str, Any]:
        with self._lock:
            uptime = round(max(0.0, time.monotonic() - self._started_at), 3)
            return {
                "status": "ok",
                "mode": "mock",
                "uptime_seconds": uptime,
            }

    def stats(self, *, compact: bool = False) -> dict[str, Any]:
        with self._lock:
            lane_counts = dict(self._lane_counts)
            total_vehicles = sum(lane_counts.values())
            busiest_lane = max(lane_counts, key=lane_counts.__getitem__)
            payload: dict[str, Any] = {
                "lane_counts": lane_counts,
                "total_vehicles": total_vehicles,
                "congestion_level": self._congestion_level,
                "fps": self._fps,
                "active_green_lane": self._active_green_lane,
            }
            if compact:
                payload["compact"] = True
                return payload

            payload["compact"] = False
            payload["summary"] = {
                "average_vehicles_per_lane": round(total_vehicles / len(VALID_LANES), 2),
                "busiest_lane": busiest_lane,
                "total_violations": len(self._violations),
                "override_count": self._override_count,
                "mode": "mock",
            }
            return payload

    def violations(
        self,
        *,
        limit: int | None = None,
        lane: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            records = list(self._violations)
            if lane is not None and lane != "":
                records = [record for record in records if record["lane"] == lane]
            total_matching = len(records)
            if limit is not None:
                records = records[:limit]
            return {
                "violations": [dict(record) for record in records],
                "total": total_matching,
                "returned": len(records),
            }

    def _build_signals_locked(self) -> dict[str, Any]:
        lanes_state: dict[str, dict[str, Any]] = {}
        for lane in VALID_LANES:
            is_green = lane == self._active_green_lane
            lanes_state[lane] = {
                "state": "GREEN" if is_green else "RED",
                "remaining_seconds": self._remaining_seconds if is_green else 0,
                "vehicle_count": self._lane_counts[lane],
            }
        return {
            "active_green_lane": self._active_green_lane,
            "remaining_seconds": self._remaining_seconds,
            "phase": "GREEN",
            "override_count": self._override_count,
            "last_override_reason": self._last_override_reason,
            "lanes": lanes_state,
        }

    def signals(self) -> dict[str, Any]:
        with self._lock:
            return self._build_signals_locked()

    def override_signal(
        self,
        lane: Any,
        *,
        duration: Any = None,
        reason: Any = None,
    ) -> dict[str, Any]:
        if not isinstance(lane, str) or lane not in VALID_LANES:
            raise ValueError(
                f"Invalid lane {lane!r}; expected one of {', '.join(VALID_LANES)}"
            )

        if duration is None:
            resolved_duration = DEFAULT_COUNTDOWN_SECONDS
        else:
            if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                raise ValueError("Field 'duration' must be a number")
            if duration < MIN_DURATION_SECONDS or duration > MAX_DURATION_SECONDS:
                raise ValueError(
                    f"Field 'duration' must be between {MIN_DURATION_SECONDS} "
                    f"and {MAX_DURATION_SECONDS} seconds"
                )
            resolved_duration = int(duration)

        if reason is not None and not isinstance(reason, str):
            raise ValueError("Field 'reason' must be a string")

        with self._lock:
            self._active_green_lane = lane
            self._remaining_seconds = resolved_duration
            self._override_count += 1
            self._last_override_reason = reason
            result = self._build_signals_locked()
            result["status"] = "overridden"
            return result


class MockAPIHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying shared mock state and optional API key."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        state: MockTrafficState,
        *,
        api_key: str | None = None,
        quiet: bool = True,
    ) -> None:
        self.state = state
        self.api_key = api_key
        self.quiet = quiet
        super().__init__(server_address, MockAPIRequestHandler)


class MockAPIRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler implementing the mock Smart Traffic Management API."""

    server: MockAPIHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if not self.server.quiet:
            super().log_message(format, *args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _check_api_key(self) -> bool:
        expected = self.server.api_key
        if not expected:
            return True
        provided = self.headers.get("X-API-Key")
        if not provided or not hmac.compare_digest(provided, expected):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized", "detail": "Missing or invalid X-API-Key header"},
            )
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing Content-Length header"})
            return None
        try:
            length = int(raw_length)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"})
            return None
        if length < 0 or length > MAX_REQUEST_BODY_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid request body size"})
            return None

        raw_body = self.rfile.read(length) if length > 0 else b""
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON payload"})
            return None

        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
            return None
        return parsed

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query, keep_blank_values=False)

        if path == "/health":
            self._send_json(HTTPStatus.OK, self.server.state.health())
            return

        if path == "/api/stats":
            compact_raw = query.get("compact", ["0"])[0].strip().lower()
            compact = compact_raw in {"1", "true", "yes"}
            self._send_json(HTTPStatus.OK, self.server.state.stats(compact=compact))
            return

        if path == "/api/violations":
            limit: int | None = None
            if "limit" in query:
                try:
                    limit = int(query["limit"][0])
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Query parameter 'limit' must be a non-negative integer"},
                    )
                    return
                if limit < 0:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Query parameter 'limit' must be a non-negative integer"},
                    )
                    return

            lane = query.get("lane", [None])[0]
            self._send_json(
                HTTPStatus.OK,
                self.server.state.violations(limit=limit, lane=lane),
            )
            return

        if path == "/api/signals":
            self._send_json(HTTPStatus.OK, self.server.state.signals())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/api/signal/override":
            if not self._check_api_key():
                return
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                result = self.server.state.override_signal(
                    payload.get("lane"),
                    duration=payload.get("duration"),
                    reason=payload.get("reason"),
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found", "path": path})


def create_mock_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    api_key: str | None = None,
) -> tuple[MockAPIHTTPServer, MockTrafficState]:
    """Create a bound mock API server and its in-memory state."""
    state = MockTrafficState()
    server = MockAPIHTTPServer((host, port), state, api_key=api_key)
    return server, state


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the standalone Smart Traffic Management mock API server."
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5050,
        help="Bind TCP port; use 0 for an ephemeral port (default: 5050)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional API key required via X-API-Key header on mutating endpoints",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable standard HTTP request logging to stderr",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    server, _ = create_mock_server(args.host, args.port, api_key=args.api_key)
    server.quiet = not args.verbose
    bound_host, bound_port = server.server_address[:2]
    print(f"Mock Smart Traffic API server listening on http://{bound_host}:{bound_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
