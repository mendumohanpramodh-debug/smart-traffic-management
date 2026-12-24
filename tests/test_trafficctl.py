"""Self-contained unit and integration tests for scripts/trafficctl.py.

Uses only Python stdlib + pytest (zero cv2, PyYAML, Flask, or YOLO weights).
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import trafficctl  # noqa: E402


class _MockTrafficServer:
    """Local ThreadingHTTPServer recording requests and serving stub responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.next_error: tuple[int, bytes, str] | None = None
        self.override_body: bytes | None = None

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record_and_dispatch(self, method: str) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                json_body = None
                if raw_body:
                    try:
                        json_body = json.loads(raw_body.decode("utf-8"))
                    except json.JSONDecodeError:
                        json_body = None

                outer.requests.append(
                    {
                        "method": method,
                        "path": parsed.path,
                        "query": query,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json_body,
                        "raw_body": raw_body,
                    }
                )

                if outer.next_error is not None:
                    code, payload, ctype = outer.next_error
                    outer.next_error = None
                    self._send(code, payload, ctype)
                    return

                if outer.override_body is not None:
                    payload = outer.override_body
                    outer.override_body = None
                    self._send(200, payload, "application/json")
                    return

                if method == "GET" and parsed.path == "/health":
                    self._send_json(
                        200,
                        {"status": "ok", "version": "2.0.0", "uptime": 42},
                    )
                    return

                if method == "GET" and parsed.path == "/api/signals":
                    self._send_json(
                        200,
                        {
                            "phase": "GREEN",
                            "green_lane": "north",
                            "emergency": False,
                            "signals": {
                                "north": {"state": "GREEN", "remaining": 12.5, "demand": 6},
                                "south": {"state": "RED", "remaining": 0.0, "demand": 2},
                            },
                        },
                    )
                    return

                if method == "GET" and parsed.path == "/api/stats":
                    self._send_json(
                        200,
                        {
                            "phase": "GREEN",
                            "green_lane": "north",
                            "vehicles_current_frame": 7,
                            "vehicles_total": 48,
                            "fps": 14.5,
                            "lane_counts": {"north": 5, "south": 2},
                        },
                    )
                    return

                if method == "GET" and parsed.path == "/api/violations":
                    self._send_json(
                        200,
                        {
                            "violations": [
                                {
                                    "id": 101,
                                    "lane": "north",
                                    "type": "red_light",
                                    "timestamp": "2026-01-01T12:00:00Z",
                                }
                            ]
                        },
                    )
                    return

                if method == "POST" and parsed.path == "/api/signal/override":
                    self._send_json(
                        200,
                        {
                            "status": "applied",
                            "lane": (json_body or {}).get("lane"),
                            "duration": (json_body or {}).get("duration"),
                            "reason": (json_body or {}).get("reason"),
                        },
                    )
                    return

                if method == "GET" and parsed.path in {
                    "/api/export/stats",
                    "/api/export/violations",
                }:
                    fmt = (query.get("format") or ["json"])[0]
                    dataset = parsed.path.rsplit("/", 1)[-1]
                    if fmt == "csv":
                        csv_data = (
                            "id,lane,type\n1,north,red_light\n"
                            if dataset == "violations"
                            else "lane,count\nnorth,5\n"
                        )
                        self._send(200, csv_data.encode("utf-8"), "text/csv")
                    else:
                        self._send_json(200, {"dataset": dataset, "rows": 1})
                    return

                self._send_json(404, {"error": f"unknown route {parsed.path}"})

            def _send(self, code: int, payload: bytes, content_type: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _send_json(self, code: int, data: Any) -> None:
                self._send(code, json.dumps(data).encode("utf-8"), "application/json")

            def do_GET(self) -> None:  # noqa: N802
                self._record_and_dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._record_and_dispatch("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


@pytest.fixture
def mock_server():
    server = _MockTrafficServer()
    try:
        yield server
    finally:
        server.close()


def test_help_and_secret_not_leaked_in_help(monkeypatch, capsys) -> None:
    secret = "super-secret-api-key-999"
    monkeypatch.setenv("TRAFFIC_API_KEY", secret)

    rc = trafficctl.main(["--help"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "trafficctl" in captured.out
    for subcmd in ("health", "status", "stats", "violations", "override", "export"):
        assert subcmd in captured.out
    assert secret not in captured.out
    assert secret not in captured.err


def test_cli_subprocess_help() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "trafficctl.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "Unified operator & developer CLI" in proc.stdout


def test_health_human_and_json(mock_server, capsys) -> None:
    rc = trafficctl.main(["--base-url", mock_server.base_url, "health"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Health: ok" in out
    assert "version=2.0.0" in out
    assert mock_server.requests[-1]["path"] == "/health"

    rc = trafficctl.main(["--base-url", mock_server.base_url, "--json", "health"])
    parsed = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert parsed["status"] == "ok"
    assert parsed["version"] == "2.0.0"


def test_status_human_and_json(mock_server, capsys) -> None:
    rc = trafficctl.main(["--base-url", mock_server.base_url, "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Signal Status" in out
    assert "north: GREEN" in out
    assert mock_server.requests[-1]["path"] == "/api/signals"

    rc = trafficctl.main(["--base-url", mock_server.base_url, "status", "--json"])
    parsed = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert parsed["green_lane"] == "north"


def test_stats_normal_compact_and_json(mock_server, capsys) -> None:
    rc = trafficctl.main(["--base-url", mock_server.base_url, "stats"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Traffic Stats" in out
    assert "vehicles_total: 48" in out
    assert mock_server.requests[-1]["path"] == "/api/stats"

    rc = trafficctl.main(["--base-url", mock_server.base_url, "stats", "--compact"])
    compact_out = capsys.readouterr().out.strip()
    assert rc == 0
    assert "\n" not in compact_out
    assert "phase=GREEN" in compact_out
    assert "lanes=north:5,south:2" in compact_out

    rc = trafficctl.main(
        ["--base-url", mock_server.base_url, "--json", "stats", "--compact"]
    )
    compact_json = capsys.readouterr().out.strip()
    assert rc == 0
    assert "\n" not in compact_json
    assert json.loads(compact_json)["vehicles_total"] == 48


def test_violations_with_filters_and_validation(mock_server, capsys) -> None:
    rc = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "violations",
            "--limit",
            "15",
            "--lane",
            "north",
            "--type",
            "red_light",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Violations (1):" in out
    assert "lane=north" in out
    req = mock_server.requests[-1]
    assert req["path"] == "/api/violations"
    assert req["query"] == {"limit": ["15"], "lane": ["north"], "type": ["red_light"]}

    rc_bad = trafficctl.main(
        ["--base-url", mock_server.base_url, "violations", "--limit", "0"]
    )
    err = capsys.readouterr().err
    assert rc_bad != 0
    assert "--limit" in err


def test_override_success_and_safety_validation(mock_server, capsys) -> None:
    rc = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "override",
            "--lane",
            "north",
            "--duration",
            "30",
            "--reason",
            "ambulance corridor",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Signal override applied" in out
    req = mock_server.requests[-1]
    assert req["method"] == "POST"
    assert req["path"] == "/api/signal/override"
    assert req["body"] == {
        "lane": "north",
        "duration": 30,
        "reason": "ambulance corridor",
    }

    # Missing required --reason must fail non-zero
    rc_missing = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "override",
            "--lane",
            "north",
            "--duration",
            "30",
        ]
    )
    assert rc_missing != 0
    capsys.readouterr()

    # Blank --reason must fail non-zero
    rc_blank = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "override",
            "--lane",
            "north",
            "--duration",
            "30",
            "--reason",
            "   ",
        ]
    )
    err = capsys.readouterr().err
    assert rc_blank != 0
    assert "--reason" in err

    # Non-positive --duration must fail non-zero
    rc_neg = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "override",
            "--lane",
            "north",
            "--duration",
            "-5",
            "--reason",
            "test",
        ]
    )
    err = capsys.readouterr().err
    assert rc_neg != 0
    assert "--duration" in err


def test_export_stdout_and_file(mock_server, tmp_path, capsys) -> None:
    # CSV to stdout
    rc = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "export",
            "--dataset",
            "violations",
            "--format",
            "csv",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "id,lane,type" in out
    assert "1,north,red_light" in out
    req = mock_server.requests[-1]
    assert req["path"] == "/api/export/violations"
    assert req["query"] == {"format": ["csv"]}

    # JSON to stdout
    rc = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "export",
            "--dataset",
            "stats",
            "--format",
            "json",
        ]
    )
    parsed = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert parsed == {"dataset": "stats", "rows": 1}

    # CSV to nested output file with --json summary
    dest = tmp_path / "exports" / "stats.csv"
    rc = trafficctl.main(
        [
            "--base-url",
            mock_server.base_url,
            "--json",
            "export",
            "--dataset",
            "stats",
            "--format",
            "csv",
            "--output",
            str(dest),
        ]
    )
    summary = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert dest.exists()
    assert dest.read_text(encoding="utf-8") == "lane,count\nnorth,5\n"
    assert summary["dataset"] == "stats"
    assert summary["format"] == "csv"
    assert summary["bytes"] == len("lane,count\nnorth,5\n")


def test_api_key_header_and_env_fallbacks(mock_server, monkeypatch, capsys) -> None:
    monkeypatch.setenv("TRAFFIC_BASE_URL", mock_server.base_url)
    monkeypatch.setenv("TRAFFIC_API_KEY", "env-key-123")

    rc = trafficctl.main(["health"])
    capsys.readouterr()
    assert rc == 0
    assert mock_server.requests[-1]["headers"].get("x-api-key") == "env-key-123"

    # Explicit --api-key overrides env var
    rc = trafficctl.main(["--api-key", "flag-key-456", "health"])
    capsys.readouterr()
    assert rc == 0
    assert mock_server.requests[-1]["headers"].get("x-api-key") == "flag-key-456"

    # When unset, header is omitted
    monkeypatch.delenv("TRAFFIC_API_KEY", raising=False)
    rc = trafficctl.main(["health"])
    capsys.readouterr()
    assert rc == 0
    assert "x-api-key" not in mock_server.requests[-1]["headers"]


def test_http_errors_and_secret_redaction(mock_server, capsys) -> None:
    secret = "top-secret-token-xyz"
    mock_server.next_error = (
        401,
        json.dumps({"error": f"invalid key {secret}"}).encode("utf-8"),
        "application/json",
    )

    rc = trafficctl.main(
        ["--base-url", mock_server.base_url, "--api-key", secret, "status"]
    )
    captured = capsys.readouterr()
    assert rc != 0
    assert captured.out == ""
    assert "HTTP 401" in captured.err
    assert secret not in captured.err
    assert "[REDACTED]" in captured.err


def test_network_and_invalid_json_errors(mock_server, capsys) -> None:
    # Invalid JSON payload from server
    mock_server.override_body = b"not-json{"
    rc_bad_json = trafficctl.main(["--base-url", mock_server.base_url, "health"])
    err = capsys.readouterr().err
    assert rc_bad_json != 0
    assert "invalid JSON" in err

    # Connection error via mocked opener
    parser = trafficctl.build_parser()
    args = parser.parse_args(["--base-url", "http://127.0.0.1:9", "health"])

    def failing_opener(req: Any, timeout: float = 10.0) -> Any:
        raise urllib.error.URLError("connection refused")

    rc_conn = trafficctl.run_command(args, opener=failing_opener)
    err = capsys.readouterr().err
    assert rc_conn != 0
    assert "Connection error" in err


def test_run_command_with_mocked_opener(capsys) -> None:
    captured_reqs: list[Any] = []

    class FakeResponse:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    def fake_opener(req: Any, timeout: float = 10.0) -> FakeResponse:
        captured_reqs.append((req, timeout))
        return FakeResponse(json.dumps({"status": "ok"}).encode("utf-8"))

    parser = trafficctl.build_parser()
    args = parser.parse_args(
        [
            "--base-url",
            "https://traffic.example.com/",
            "--api-key",
            "key-abc",
            "--timeout",
            "3.5",
            "--json",
            "health",
        ]
    )
    rc = trafficctl.run_command(args, opener=fake_opener)
    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out) == {"status": "ok"}
    assert len(captured_reqs) == 1
    req, timeout = captured_reqs[0]
    assert req.full_url == "https://traffic.example.com/health"
    assert req.get_header("X-api-key") == "key-abc"
    assert timeout == 3.5


def test_invalid_base_url_and_timeout(capsys) -> None:
    rc_url = trafficctl.main(["--base-url", "ftp://invalid.local", "health"])
    err = capsys.readouterr().err
    assert rc_url != 0
    assert "--base-url" in err

    rc_timeout = trafficctl.main(["--timeout", "0", "health"])
    err = capsys.readouterr().err
    assert rc_timeout != 0
    assert "--timeout" in err
