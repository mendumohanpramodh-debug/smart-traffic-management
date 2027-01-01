"""Self-contained pytest suite for scripts/load_test.py (stdlib only)."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import load_test


@contextmanager
def _local_http_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> Iterator[tuple[str, ThreadingHTTPServer]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Unit tests: compute_percentile
# ---------------------------------------------------------------------------


def test_compute_percentile_empty_and_single() -> None:
    assert load_test.compute_percentile([], 50) == 0.0
    assert load_test.compute_percentile([], 95) == 0.0
    assert load_test.compute_percentile([42.5], 0) == 42.5
    assert load_test.compute_percentile([42.5], 50) == 42.5
    assert load_test.compute_percentile([42.5], 100) == 42.5


def test_compute_percentile_interpolation_and_bounds() -> None:
    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert load_test.compute_percentile(values, 0) == 10.0
    assert load_test.compute_percentile(values, 50) == 30.0
    assert load_test.compute_percentile(values, 25) == 20.0
    assert load_test.compute_percentile(values, 75) == 40.0
    assert load_test.compute_percentile(values, 95) == pytest.approx(48.0)
    assert load_test.compute_percentile(values, 99) == pytest.approx(49.6)
    assert load_test.compute_percentile(values, 100) == 50.0


def test_compute_percentile_invalid_pct_raises() -> None:
    with pytest.raises(ValueError):
        load_test.compute_percentile([1.0, 2.0], -1.0)
    with pytest.raises(ValueError):
        load_test.compute_percentile([1.0, 2.0], 100.1)


# ---------------------------------------------------------------------------
# Unit tests: summarize_results & SLA evaluation
# ---------------------------------------------------------------------------


def test_summarize_results_all_success() -> None:
    latencies = [10.0, 20.0, 30.0, 40.0, 50.0]
    statuses = [200, 200, 201, 204, 200]
    report = load_test.summarize_results(
        latencies,
        statuses,
        duration_seconds=2.5,
        max_p95_ms=50.0,
        max_error_rate=0.0,
    )

    assert isinstance(report, load_test.LoadTestReport)
    assert report.total_requests == 5
    assert report.succeeded == 5
    assert report.failed == 0
    assert report.error_rate == 0.0
    assert report.duration_seconds == 2.5
    assert report.rps == pytest.approx(2.0)
    assert report.latency_ms["min"] == 10.0
    assert report.latency_ms["mean"] == pytest.approx(30.0)
    assert report.latency_ms["p50"] == 30.0
    assert report.latency_ms["p95"] == pytest.approx(48.0)
    assert report.latency_ms["p99"] == pytest.approx(49.6)
    assert report.latency_ms["max"] == 50.0
    assert report.status_counts == {"200": 3, "201": 1, "204": 1}
    assert report.sla_passed is True


def test_summarize_results_with_errors_and_network_failures() -> None:
    latencies = [5.0, 15.0, 25.0, 100.0]
    statuses: list[int | None] = [200, 500, 503, None]
    report = load_test.summarize_results(
        latencies,
        statuses,
        duration_seconds=1.0,
    )

    assert report.total_requests == 4
    assert report.succeeded == 1
    assert report.failed == 3
    assert report.error_rate == pytest.approx(0.75)
    assert report.status_counts == {"200": 1, "500": 1, "503": 1, "error": 1}
    assert report.sla_passed is True


def test_summarize_results_sla_violations() -> None:
    latencies = [10.0, 20.0, 30.0, 200.0]
    statuses = [200, 200, 200, 500]

    p95_fail = load_test.summarize_results(
        latencies,
        statuses,
        duration_seconds=1.0,
        max_p95_ms=50.0,
    )
    assert p95_fail.sla_passed is False

    err_fail = load_test.summarize_results(
        latencies,
        statuses,
        duration_seconds=1.0,
        max_error_rate=0.10,
    )
    assert err_fail.sla_passed is False

    both_pass = load_test.summarize_results(
        latencies,
        statuses,
        duration_seconds=1.0,
        max_p95_ms=250.0,
        max_error_rate=0.25,
    )
    assert both_pass.sla_passed is True


def test_summarize_results_empty_and_zero_duration() -> None:
    report = load_test.summarize_results([], [], duration_seconds=0.0)
    assert report.total_requests == 0
    assert report.succeeded == 0
    assert report.failed == 0
    assert report.error_rate == 0.0
    assert report.rps == 0.0
    assert report.latency_ms == {
        "min": 0.0,
        "mean": 0.0,
        "p50": 0.0,
        "p95": 0.0,
        "p99": 0.0,
        "max": 0.0,
    }
    assert report.status_counts == {}
    assert report.sla_passed is True


# ---------------------------------------------------------------------------
# End-to-end concurrent HTTP tests against ThreadingHTTPServer
# ---------------------------------------------------------------------------


def test_end_to_end_concurrent_success_with_api_key_and_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_lock = threading.Lock()
    seen_api_keys: list[str | None] = []
    seen_methods: list[str] = []

    class OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with seen_lock:
                seen_api_keys.append(self.headers.get("X-API-Key"))
                seen_methods.append("GET")
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _local_http_server(OkHandler) as (base_url, _):
        exit_code = load_test.main(
            [
                "--url",
                f"{base_url}/health",
                "--requests",
                "16",
                "--concurrency",
                "4",
                "--api-key",
                "test-secret-key",
                "--max-p95-ms",
                "5000",
                "--max-error-rate",
                "0.0",
                "--json",
            ]
        )

    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert payload["total_requests"] == 16
    assert payload["succeeded"] == 16
    assert payload["failed"] == 0
    assert payload["error_rate"] == 0.0
    assert payload["status_counts"] == {"200": 16}
    assert payload["sla_passed"] is True
    assert payload["rps"] > 0.0
    assert set(payload["latency_ms"].keys()) == {"min", "mean", "p50", "p95", "p99", "max"}
    assert payload["latency_ms"]["min"] <= payload["latency_ms"]["p50"] <= payload["latency_ms"]["max"]
    assert seen_api_keys == ["test-secret-key"] * 16
    assert seen_methods == ["GET"] * 16


def test_end_to_end_500_responses_trigger_sla_exit_code_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    counter_lock = threading.Lock()
    counter = {"n": 0}

    class FlakyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with counter_lock:
                counter["n"] += 1
                idx = counter["n"]
            if idx % 2 == 0:
                body = b"internal error"
                self.send_response(500)
            else:
                body = b"ok"
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _local_http_server(FlakyHandler) as (base_url, _):
        exit_code = load_test.main(
            [
                "--url",
                f"{base_url}/flaky",
                "--requests",
                "10",
                "--concurrency",
                "4",
                "--max-error-rate",
                "0.1",
                "--json",
            ]
        )

    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_requests"] == 10
    assert payload["succeeded"] == 5
    assert payload["failed"] == 5
    assert payload["error_rate"] == pytest.approx(0.5)
    assert payload["status_counts"] == {"200": 5, "500": 5}
    assert payload["sla_passed"] is False


def test_end_to_end_p95_sla_violation_exits_2_human_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(0.03)
            body = b"slow"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _local_http_server(SlowHandler) as (base_url, _):
        exit_code = load_test.main(
            [
                "--url",
                f"{base_url}/slow",
                "--requests",
                "4",
                "--concurrency",
                "2",
                "--max-p95-ms",
                "5.0",
            ]
        )

    assert exit_code == 2
    out = capsys.readouterr().out
    assert "SLA:        FAIL" in out
    assert "200=4" in out
