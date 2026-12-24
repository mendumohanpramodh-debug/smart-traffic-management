"""Standalone stdlib-only local webhook mock & HMAC signature-verifier server.

Intended for integration testing and local developer workflows without
requiring external services or third-party dependencies.

Usage as a Python context manager::

    from scripts.webhook_mock_server import WebhookMockServer, compute_signature

    with WebhookMockServer(secret="super-secret") as server:
        # Send POST requests to server.webhook_url
        # Inspect deliveries via server.deliveries or GET server.inspect_url
        ...

Usage as a CLI::

    python scripts/webhook_mock_server.py --host 127.0.0.1 --port 8085 --status 200
    WEBHOOK_SECRET=my-secret python scripts/webhook_mock_server.py --secret-env WEBHOOK_SECRET
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
import threading
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

LOGGER = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Traffic-Signature"
TIMESTAMP_HEADER = "X-Traffic-Timestamp"
SIGNATURE_PREFIX = "v1="
INSPECT_PATH = "/_inspect"
RESET_PATH = "/_reset"


def _to_bytes(value: str | bytes) -> bytes:
    return value.encode("utf-8") if isinstance(value, str) else bytes(value)


def _validate_status_code(code: int) -> int:
    if isinstance(code, bool) or not isinstance(code, int) or not (100 <= code <= 599):
        raise ValueError(f"HTTP status code must be an integer in 100..599, got {code!r}")
    return code


def _normalize_webhook_path(path: str) -> str:
    if not path:
        raise ValueError("webhook_path must be a non-empty string")
    if path == "*":
        return "*"
    return path if path.startswith("/") else f"/{path}"


def compute_signature(body: bytes, secret: str | bytes, timestamp: str | int) -> str:
    """Compute ``v1=<hmac-sha256-hex>`` over ``f"{timestamp}.".encode() + body``."""
    payload = f"{timestamp}.".encode("utf-8") + body
    digest = hmac.new(_to_bytes(secret), payload, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def _parse_signature_header(
    signature: str, header_timestamp: str | None
) -> tuple[str | None, str | None]:
    """Extract ``(timestamp, v1_signature)`` from ``X-Traffic-Signature``.

    Supports both:
    - ``v1=<hex>`` paired with an ``X-Traffic-Timestamp`` header
    - ``t=<timestamp>,v1=<hex>`` structured signature headers
    """
    cleaned = signature.strip()
    if not cleaned:
        return header_timestamp, None

    if cleaned.startswith(SIGNATURE_PREFIX) and "," not in cleaned:
        return header_timestamp, cleaned

    extracted_ts = header_timestamp
    extracted_sig: str | None = None
    for part in cleaned.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t" and not extracted_ts:
            extracted_ts = value.strip()
        elif key == "v1":
            extracted_sig = f"{SIGNATURE_PREFIX}{value.strip()}"
    return extracted_ts, extracted_sig


def verify_signature(
    body: bytes,
    secret: str | bytes,
    timestamp: str | int | None,
    signature: str | None,
) -> bool:
    """Verify ``X-Traffic-Signature`` using constant-time HMAC comparison."""
    if not signature:
        return False

    header_ts = str(timestamp).strip() if timestamp is not None else None
    resolved_ts, resolved_sig = _parse_signature_header(signature, header_ts)
    if not resolved_ts or not resolved_sig:
        return False

    expected = compute_signature(body=body, secret=secret, timestamp=resolved_ts)
    return hmac.compare_digest(resolved_sig, expected)


@dataclass(frozen=True)
class RecordedDelivery:
    """Immutable record of a single webhook POST delivery."""

    method: str
    path: str
    headers: dict[str, str]
    raw_body: str
    json: Any
    timestamp: str
    signature_timestamp: str | None
    signature_valid: bool | None
    status_code: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "path": self.path,
            "headers": dict(self.headers),
            "raw_body": self.raw_body,
            "json": self.json,
            "timestamp": self.timestamp,
            "signature_timestamp": self.signature_timestamp,
            "signature_valid": self.signature_valid,
            "status_code": self.status_code,
        }


class _WebhookState:
    """Thread-safe delivery store and response-status override queue."""

    def __init__(
        self,
        *,
        secret: str | None,
        response_status: int,
        max_records: int,
        webhook_path: str,
    ) -> None:
        self.secret = secret
        self.response_status = response_status
        self.max_records = max_records
        self.webhook_path = webhook_path
        self._lock = threading.Lock()
        self._deliveries: deque[RecordedDelivery] = deque(maxlen=max_records)
        self._total_received = 0
        self._status_queue: deque[int] = deque()

    def matches_webhook_path(self, request_path: str) -> bool:
        if self.webhook_path == "*":
            return True
        return request_path == self.webhook_path

    def queue_status_codes(self, codes: Iterable[int]) -> None:
        validated = [_validate_status_code(code) for code in codes]
        with self._lock:
            self._status_queue.extend(validated)

    def next_status_code(self) -> int:
        with self._lock:
            if self._status_queue:
                return self._status_queue.popleft()
            return self.response_status

    def record(self, delivery: RecordedDelivery) -> None:
        with self._lock:
            self._deliveries.append(delivery)
            self._total_received += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            deliveries = [item.to_dict() for item in self._deliveries]
            return {
                "count": len(deliveries),
                "total_received": self._total_received,
                "max_records": self.max_records,
                "deliveries": deliveries,
            }

    def deliveries_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.to_dict() for item in self._deliveries]

    def reset(self) -> None:
        with self._lock:
            self._deliveries.clear()
            self._total_received = 0
            self._status_queue.clear()


class _ThreadedWebhookHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        state: _WebhookState,
    ) -> None:
        self.webhook_state = state
        super().__init__(server_address, handler_cls)


class _WebhookRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _ThreadedWebhookHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: dict[str, Any] | None) -> None:
        if status_code in (204, 304) or 100 <= status_code < 200:
            self.send_response(status_code)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        body = json.dumps(payload or {}, separators=(",", ":")).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            self._send_json(400, {"error": "invalid_content_length"})
            return None
        if length < 0:
            self._send_json(400, {"error": "invalid_content_length"})
            return None
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        state = self.server.webhook_state
        if path == INSPECT_PATH:
            self._send_json(200, state.snapshot())
            return
        self._send_json(404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        state = self.server.webhook_state

        if path == RESET_PATH:
            # Drain any request body so keep-alive/HTTP clients close cleanly.
            if self._read_body() is None:
                return
            state.reset()
            self._send_json(200, {"status": "reset", "count": 0})
            return

        if not state.matches_webhook_path(path):
            if self._read_body() is None:
                return
            self._send_json(404, {"error": "not_found", "path": path})
            return

        body = self._read_body()
        if body is None:
            return

        raw_body = body.decode("utf-8", errors="replace")
        try:
            parsed_json: Any = json.loads(raw_body) if raw_body else None
        except json.JSONDecodeError:
            parsed_json = None

        headers_dict = {key: value for key, value in self.headers.items()}
        sig_header = self.headers.get(SIGNATURE_HEADER)
        ts_header = self.headers.get(TIMESTAMP_HEADER)
        received_at = datetime.now(timezone.utc).isoformat()

        if state.secret is not None:
            is_valid = verify_signature(
                body=body,
                secret=state.secret,
                timestamp=ts_header,
                signature=sig_header,
            )
            signature_valid: bool | None = is_valid
            status_code = state.next_status_code() if is_valid else 401
        else:
            signature_valid = None
            status_code = state.next_status_code()

        delivery = RecordedDelivery(
            method="POST",
            path=path,
            headers=headers_dict,
            raw_body=raw_body,
            json=parsed_json,
            timestamp=received_at,
            signature_timestamp=ts_header,
            signature_valid=signature_valid,
            status_code=status_code,
        )
        state.record(delivery)

        if status_code == 401 and signature_valid is False:
            self._send_json(401, {"error": "invalid_signature"})
            return

        self._send_json(
            status_code,
            {
                "status": "ok" if 200 <= status_code < 300 else "error",
                "status_code": status_code,
                "signature_valid": signature_valid,
            },
        )


class WebhookMockServer:
    """Local threaded HTTP server for mocking and inspecting webhook deliveries."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        secret: str | None = None,
        response_status: int = 200,
        max_records: int = 500,
        webhook_path: str = "/webhook",
    ) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
            raise ValueError(f"max_records must be an integer >= 1, got {max_records!r}")
        validated_status = _validate_status_code(response_status)
        normalized_path = _normalize_webhook_path(webhook_path)

        self._host = host
        self._configured_port = port
        self._state = _WebhookState(
            secret=secret,
            response_status=validated_status,
            max_records=max_records,
            webhook_path=normalized_path,
        )
        self._httpd: _ThreadedWebhookHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

    @property
    def host(self) -> str:
        if self._httpd is not None:
            return str(self._httpd.server_address[0])
        return self._host

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._configured_port

    @property
    def webhook_path(self) -> str:
        return self._state.webhook_path

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def webhook_url(self) -> str:
        path = "/webhook" if self._state.webhook_path == "*" else self._state.webhook_path
        return f"{self.base_url}{path}"

    @property
    def inspect_url(self) -> str:
        return f"{self.base_url}{INSPECT_PATH}"

    @property
    def reset_url(self) -> str:
        return f"{self.base_url}{RESET_PATH}"

    @property
    def deliveries(self) -> list[dict[str, Any]]:
        """Return a thread-safe snapshot of recorded deliveries."""
        return self._state.deliveries_list()

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def queue_status_codes(self, codes: Iterable[int]) -> None:
        """Queue transient HTTP status codes to return for subsequent valid deliveries."""
        self._state.queue_status_codes(codes)

    def reset(self) -> None:
        """Clear recorded deliveries and any queued status code overrides."""
        self._state.reset()

    def start(self) -> WebhookMockServer:
        """Bind the HTTP socket and start serving in a background daemon thread."""
        with self._lifecycle_lock:
            if self._httpd is not None:
                return self
            httpd = _ThreadedWebhookHTTPServer(
                (self._host, self._configured_port),
                _WebhookRequestHandler,
                self._state,
            )
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.05},
                name=f"webhook-mock-{httpd.server_address[1]}",
                daemon=True,
            )
            self._httpd = httpd
            self._thread = thread
            thread.start()
        return self

    def stop(self) -> None:
        """Shut down the HTTP server, close the socket, and join the server thread."""
        with self._lifecycle_lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None

        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def serve_forever(self) -> None:
        """Bind and serve in the foreground until interrupted."""
        httpd = _ThreadedWebhookHTTPServer(
            (self._host, self._configured_port),
            _WebhookRequestHandler,
            self._state,
        )
        with self._lifecycle_lock:
            self._httpd = httpd
        try:
            httpd.serve_forever(poll_interval=0.2)
        finally:
            httpd.server_close()
            with self._lifecycle_lock:
                self._httpd = None

    def __enter__(self) -> WebhookMockServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local webhook mock and HMAC-SHA256 signature-verifier server."
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8085,
        help="TCP port to listen on; use 0 for an ephemeral port (default: 8085).",
    )
    parser.add_argument(
        "--secret-env",
        default=None,
        help="Environment variable name containing the HMAC-SHA256 signing secret.",
    )
    parser.add_argument(
        "--status",
        type=int,
        default=200,
        help="Default HTTP status code returned for valid webhook POSTs (default: 200).",
    )
    parser.add_argument(
        "--path",
        default="/webhook",
        help="Webhook POST path to accept, or '*' for any path (default: /webhook).",
    )
    parser.add_argument(
        "--max-records",
        type=int,
        default=500,
        help="Maximum number of deliveries retained in memory (default: 500).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    secret: str | None = None
    if args.secret_env is not None:
        secret = os.environ.get(args.secret_env)
        if not secret:
            print(
                f"error: environment variable {args.secret_env!r} is not set or empty",
                file=sys.stderr,
            )
            return 2

    try:
        server = WebhookMockServer(
            host=args.host,
            port=args.port,
            secret=secret,
            response_status=args.status,
            max_records=args.max_records,
            webhook_path=args.path,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    with server:
        sig_mode = f"HMAC-SHA256 via ${args.secret_env}" if args.secret_env else "disabled"
        print(
            f"Webhook mock server listening on {server.webhook_url} "
            f"(inspect: {server.inspect_url}, reset: {server.reset_url}, "
            f"status: {args.status}, signature: {sig_mode})",
            flush=True,
        )
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            print("\nShutting down webhook mock server.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
