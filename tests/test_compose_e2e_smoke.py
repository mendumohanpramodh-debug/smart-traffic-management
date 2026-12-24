"""Self-contained tests for scripts/compose_e2e_smoke.py using an ephemeral stdlib HTTP server."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.compose_e2e_smoke import (  # noqa: E402
    SmokeCheckResult,
    SmokeReport,
    main,
    run_smoke_suite,
)


@contextmanager
def _ephemeral_server(
    *,
    healthz_status: int = 200,
    readyz_status: int = 200,
    readyz_body: bytes | None = None,
    unauth_status: int = 401,
    expected_api_key: str = "test-secret-key",
    stats_body: bytes | None = None,
) -> Iterator[str]:
    """Start a ThreadingHTTPServer on 127.0.0.1:0 and yield its base URL."""
    readyz_payload = (
        readyz_body
        if readyz_body is not None
        else json.dumps(
            {
                "status": "ready" if readyz_status == 200 else "not_ready",
                "detector": readyz_status == 200,
                "worker": True,
                "database": True,
            }
        ).encode("utf-8")
    )
    stats_payload = (
        stats_body
        if stats_body is not None
        else json.dumps({"vehicles_current_frame": 4, "fps": 24.5}).encode("utf-8")
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(
            self,
            status: int,
            body: bytes,
            content_type: str = "application/json",
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                payload = json.dumps({"status": "ok"}).encode("utf-8")
                self._send(healthz_status, payload)
                return

            if self.path == "/readyz":
                self._send(readyz_status, readyz_payload)
                return

            if self.path == "/api/stats":
                api_key = self.headers.get("X-API-Key")
                if api_key is None:
                    headers = {"Location": "/login"} if unauth_status == 302 else None
                    body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                    self._send(unauth_status, body, extra_headers=headers)
                    return
                if api_key == expected_api_key:
                    self._send(200, stats_payload)
                    return
                self._send(401, json.dumps({"error": "invalid api key"}).encode("utf-8"))
                return

            self._send(404, json.dumps({"error": "not found"}).encode("utf-8"))

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_smoke_result_is_frozen_and_serializable() -> None:
    result = SmokeCheckResult(
        name="healthz",
        passed=True,
        status_code=200,
        latency_ms=1.25,
        detail="HTTP 200 OK",
    )
    with pytest.raises(FrozenInstanceError):
        result.passed = False  # type: ignore[misc]

    report = SmokeReport(
        base_url="http://127.0.0.1:5000",
        passed=True,
        total=1,
        failed=0,
        checks=[result],
    )
    assert report.to_dict() == {
        "base_url": "http://127.0.0.1:5000",
        "passed": True,
        "total": 1,
        "failed": 0,
        "checks": [
            {
                "name": "healthz",
                "passed": True,
                "status_code": 200,
                "latency_ms": 1.25,
                "detail": "HTTP 200 OK",
            }
        ],
    }


def test_smoke_suite_passes_unauthenticated(capsys: pytest.CaptureFixture[str]) -> None:
    with _ephemeral_server() as base_url:
        report = run_smoke_suite(f"{base_url}/", timeout_s=3.0)
        assert report.passed is True
        assert report.total == 3
        assert report.failed == 0
        assert report.base_url == base_url
        assert [c.name for c in report.checks] == [
            "healthz",
            "readyz",
            "api_stats_unauthenticated",
        ]
        assert [c.status_code for c in report.checks] == [200, 200, 401]

        exit_code = main(["--base-url", base_url, "--json"])
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["passed"] is True
        assert payload["total"] == 3
        assert payload["failed"] == 0


def test_smoke_suite_passes_with_api_key(capsys: pytest.CaptureFixture[str]) -> None:
    with _ephemeral_server(expected_api_key="my-live-key") as base_url:
        report = run_smoke_suite(base_url, api_key="my-live-key", timeout_s=3.0)
        assert report.passed is True
        assert report.total == 4
        assert report.failed == 0
        assert [c.name for c in report.checks] == [
            "healthz",
            "readyz",
            "api_stats_unauthenticated",
            "api_stats_authenticated",
        ]
        assert [c.status_code for c in report.checks] == [200, 200, 401, 200]

        exit_code = main(["--base-url", base_url, "--api-key", "my-live-key", "--json"])
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["passed"] is True
        assert payload["total"] == 4


def test_smoke_suite_accepts_503_readyz_json_and_302_login_redirect() -> None:
    with _ephemeral_server(readyz_status=503, unauth_status=302) as base_url:
        report = run_smoke_suite(base_url, timeout_s=3.0)
        assert report.passed is True
        assert report.total == 3
        assert report.failed == 0
        assert [c.status_code for c in report.checks] == [200, 503, 302]


def test_smoke_suite_fails_on_healthz_500(capsys: pytest.CaptureFixture[str]) -> None:
    with _ephemeral_server(healthz_status=500) as base_url:
        report = run_smoke_suite(base_url, timeout_s=3.0)
        assert report.passed is False
        assert report.total == 3
        assert report.failed == 1
        assert report.checks[0].name == "healthz"
        assert report.checks[0].passed is False
        assert report.checks[0].status_code == 500

        exit_code = main(["--base-url", base_url])
        assert exit_code == 1
        output = capsys.readouterr().out
        assert "[FAIL] healthz" in output
        assert "FAILED" in output


def test_smoke_suite_fails_on_non_json_readyz() -> None:
    with _ephemeral_server(readyz_status=200, readyz_body=b"not-json") as base_url:
        report = run_smoke_suite(base_url, timeout_s=3.0)
        assert report.passed is False
        assert report.failed == 1
        assert report.checks[1].name == "readyz"
        assert report.checks[1].passed is False
        assert report.checks[1].status_code == 200


def test_smoke_cli_dry_run_json_makes_no_network_calls(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(
        [
            "--base-url",
            "http://127.0.0.1:1",
            "--api-key",
            "dummy-key",
            "--dry-run",
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["total"] == 4
    assert payload["failed"] == 0
    assert payload["base_url"] == "http://127.0.0.1:1"
    assert [c["name"] for c in payload["checks"]] == [
        "healthz",
        "readyz",
        "api_stats_unauthenticated",
        "api_stats_authenticated",
    ]
    assert all(c["status_code"] is None and c["latency_ms"] == 0.0 for c in payload["checks"])


def test_smoke_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "compose_e2e_smoke.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--base-url" in proc.stdout
    assert "--api-key" in proc.stdout
    assert "--timeout" in proc.stdout
    assert "--dry-run" in proc.stdout
    assert "--json" in proc.stdout
