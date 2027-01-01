"""Self-contained pytest suite for the Smart Traffic Management Python SDK.

Uses a real local ``http.server.ThreadingHTTPServer`` with zero external
dependencies (no cv2, PyYAML, Flask, or YOLO weights).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from sdk.python import (
    RetryConfig,
    TrafficAPIError,
    TrafficAuthError,
    TrafficClient,
    TrafficConnectionError,
    TrafficRateLimitError,
)


class _RecordedRequest:
    def __init__(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.headers = headers
        self.body = body


class _MockTrafficServer:
    """Lightweight local HTTP server simulating the Smart Traffic API."""

    def __init__(self) -> None:
        self.requests: list[_RecordedRequest] = []
        self.scripted_responses: dict[str, list[tuple[int, Any, str]]] = {}
        self.lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()
            self.scripted_responses.clear()

    def queue_response(
        self,
        path: str,
        status: int,
        body: Any,
        content_type: str = "application/json",
    ) -> None:
        with self.lock:
            self.scripted_responses.setdefault(path, []).append((status, body, content_type))

    def _pop_scripted(self, path: str) -> tuple[int, Any, str] | None:
        with self.lock:
            queue = self.scripted_responses.get(path)
            if queue:
                return queue.pop(0)
        return None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: int, body: Any, content_type: str = "application/json") -> None:
                if isinstance(body, (dict, list)):
                    raw = json.dumps(body).encode("utf-8")
                elif isinstance(body, str):
                    raw = body.encode("utf-8")
                elif body is None:
                    raw = b""
                else:
                    raw = bytes(body)
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def _handle(self, method: str) -> None:
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent.lock:
                    parent.requests.append(
                        _RecordedRequest(method, parsed.path, query, headers, raw_body)
                    )

                scripted = parent._pop_scripted(parsed.path)
                if scripted is not None:
                    self._send(*scripted)
                    return

                # Default route implementations
                if method == "GET" and parsed.path.endswith("/healthz"):
                    self._send(200, {"status": "ok", "version": "2.0.0"})
                elif method == "GET" and parsed.path.endswith("/api/stats"):
                    compact = query.get("compact", [""])[0] == "1"
                    self._send(
                        200,
                        {
                            "vehicles_current_frame": 7,
                            "compact": compact,
                            "green_lane": "north",
                        },
                    )
                elif method == "GET" and parsed.path.endswith("/api/violations"):
                    self._send(
                        200,
                        {
                            "recent": [{"id": 1, "lane": "north", "violation_type": "red_light"}],
                            "filters": {k: v[0] for k, v in query.items()},
                        },
                    )
                elif method == "GET" and parsed.path.endswith("/api/signals/events"):
                    self._send(
                        200,
                        {
                            "events": [{"lane": "north", "new_state": "GREEN"}],
                            "limit": query.get("limit", [None])[0],
                        },
                    )
                elif method == "GET" and parsed.path.endswith("/api/signals"):
                    self._send(
                        200,
                        {
                            "signals": {"phase": "GREEN", "green_lane": "north"},
                            "recent": [],
                        },
                    )
                elif method == "POST" and parsed.path.endswith("/api/override"):
                    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    self._send(
                        200,
                        {
                            "status": "ok",
                            "lane": payload.get("lane"),
                            "duration": payload.get("duration", 30),
                            "reason": payload.get("reason", ""),
                        },
                    )
                elif method == "GET" and parsed.path.endswith("/api/export"):
                    dataset = query.get("dataset", ["stats"])[0]
                    fmt = query.get("format", ["json"])[0]
                    if fmt == "csv":
                        self._send(200, "lane,count\nnorth,5\n", content_type="text/csv")
                    else:
                        self._send(200, {"dataset": dataset, "format": fmt, "rows": []})
                else:
                    self._send(404, {"error": "not found"})

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        return Handler


@pytest.fixture(scope="module")
def mock_server():
    server = _MockTrafficServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def _reset_server(mock_server: _MockTrafficServer):
    mock_server.reset()


def test_all_sdk_methods(mock_server: _MockTrafficServer) -> None:
    with TrafficClient(mock_server.base_url) as client:
        assert client.health() == {"status": "ok", "version": "2.0.0"}

        stats_full = client.stats()
        assert stats_full["compact"] is False
        stats_compact = client.stats(compact=True)
        assert stats_compact["compact"] is True

        viols = client.violations(limit=10, lane="north", violation_type="red_light")
        assert viols["filters"] == {
            "limit": "10",
            "lane": "north",
            "violation_type": "red_light",
        }

        events = client.signal_events(limit=5)
        assert events["limit"] == "5"
        assert events["events"][0]["lane"] == "north"

        sig = client.signals()
        assert sig["signals"]["green_lane"] == "north"

        override = client.force_green("east", duration=45, reason="ambulance")
        assert override == {
            "status": "ok",
            "lane": "east",
            "duration": 45,
            "reason": "ambulance",
        }

        exported_json = client.export_data(dataset="violations", fmt="json")
        assert exported_json == {"dataset": "violations", "format": "json", "rows": []}

        exported_csv = client.export_data(dataset="stats", fmt="csv")
        assert exported_csv == "lane,count\nnorth,5\n"


def test_auth_headers_and_user_agent(mock_server: _MockTrafficServer) -> None:
    with TrafficClient(
        mock_server.base_url,
        api_key="my-secret-api-key",
        bearer_token="my-secret-jwt-token",
        user_agent="custom-agent/2.0",
    ) as client:
        client.health()

    assert len(mock_server.requests) == 1
    headers = mock_server.requests[0].headers
    assert headers["x-api-key"] == "my-secret-api-key"
    assert headers["authorization"] == "Bearer my-secret-jwt-token"
    assert headers["user-agent"] == "custom-agent/2.0"


def test_safe_url_joining_with_prefix_and_trailing_slashes(
    mock_server: _MockTrafficServer,
) -> None:
    with TrafficClient(f"{mock_server.base_url}/traffic/v1///") as client:
        result = client.health()
        assert result["status"] == "ok"

    assert mock_server.requests[0].path == "/traffic/v1/healthz"


def test_retry_and_exponential_backoff_on_503_and_429(
    mock_server: _MockTrafficServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    mock_server.queue_response("/api/stats", 503, {"error": "unavailable"})
    mock_server.queue_response("/api/stats", 429, {"error": "rate limited"})
    mock_server.queue_response("/api/stats", 200, {"vehicles_current_frame": 12})

    retry_cfg = RetryConfig(max_retries=2, backoff_seconds=0.1)
    with TrafficClient(mock_server.base_url, retry_config=retry_cfg) as client:
        data = client.stats()

    assert data == {"vehicles_current_frame": 12}
    assert len(mock_server.requests) == 3
    assert sleeps == pytest.approx([0.1, 0.2])


def test_rate_limit_exhausted_raises_rate_limit_error(
    mock_server: _MockTrafficServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _: None)
    for _ in range(3):
        mock_server.queue_response("/api/stats", 429, {"error": "too many requests"})

    retry_cfg = RetryConfig(max_retries=2, backoff_seconds=0.01)
    with TrafficClient(mock_server.base_url, retry_config=retry_cfg) as client:
        with pytest.raises(TrafficRateLimitError) as exc_info:
            client.stats()

    assert exc_info.value.status_code == 429
    assert exc_info.value.message == "too many requests"
    assert exc_info.value.payload == {"error": "too many requests"}
    assert len(mock_server.requests) == 3


@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (400, TrafficAPIError),
        (401, TrafficAuthError),
        (403, TrafficAuthError),
        (404, TrafficAPIError),
    ],
)
def test_non_retryable_statuses_never_retry(
    mock_server: _MockTrafficServer,
    status_code: int,
    expected_exc: type[TrafficAPIError],
) -> None:
    mock_server.queue_response("/api/stats", status_code, {"error": f"err-{status_code}"})
    # Even if someone includes 401/404 in retry_statuses, client must never retry them.
    retry_cfg = RetryConfig(
        max_retries=3,
        backoff_seconds=0.01,
        retry_statuses=(400, 401, 403, 404, 429, 503),
    )
    with TrafficClient(mock_server.base_url, retry_config=retry_cfg) as client:
        with pytest.raises(expected_exc) as exc_info:
            client.stats()

    assert exc_info.value.status_code == status_code
    assert exc_info.value.message == f"err-{status_code}"
    assert len(mock_server.requests) == 1


def test_connection_error_retries_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    # Reserve an ephemeral port and close it immediately so connection is refused.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    retry_cfg = RetryConfig(max_retries=2, backoff_seconds=0.05)
    with TrafficClient(
        f"http://127.0.0.1:{unused_port}",
        timeout=1.0,
        retry_config=retry_cfg,
    ) as client:
        with pytest.raises(TrafficConnectionError) as exc_info:
            client.health()

    assert exc_info.value.status_code is None
    assert sleeps == pytest.approx([0.05, 0.10])


def test_exception_hierarchy() -> None:
    assert issubclass(TrafficAPIError, Exception)
    assert issubclass(TrafficAuthError, TrafficAPIError)
    assert issubclass(TrafficRateLimitError, TrafficAPIError)
    assert issubclass(TrafficConnectionError, TrafficAPIError)


def test_context_manager_and_close(mock_server: _MockTrafficServer) -> None:
    client = TrafficClient(mock_server.base_url)
    assert client.closed is False
    with client as entered:
        assert entered is client
        assert entered.health()["status"] == "ok"
    assert client.closed is True
    with pytest.raises(RuntimeError, match="closed"):
        client.health()


def test_repr_redacts_credentials() -> None:
    secret_key = "sk-live-super-secret-key-12345"
    secret_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secret"
    client = TrafficClient(
        "http://user:superpass@127.0.0.1:5000",
        api_key=secret_key,
        bearer_token=secret_token,
    )
    rendered = repr(client)
    assert secret_key not in rendered
    assert secret_token not in rendered
    assert "superpass" not in rendered
    assert "api_key='***'" in rendered
    assert "bearer_token='***'" in rendered

    client_no_auth = TrafficClient("http://127.0.0.1:5000")
    rendered_no_auth = repr(client_no_auth)
    assert "api_key=None" in rendered_no_auth
    assert "bearer_token=None" in rendered_no_auth


def test_validation_errors() -> None:
    with pytest.raises(ValueError, match="base_url"):
        TrafficClient("ftp://127.0.0.1:5000")
    with pytest.raises(ValueError, match="timeout"):
        TrafficClient("http://127.0.0.1:5000", timeout=0)
    with pytest.raises(ValueError, match="max_retries"):
        RetryConfig(max_retries=-1)
    with pytest.raises(ValueError, match="backoff_seconds"):
        RetryConfig(backoff_seconds=-0.1)
    with TrafficClient("http://127.0.0.1:5000") as client:
        with pytest.raises(ValueError, match="lane"):
            client.force_green("")
