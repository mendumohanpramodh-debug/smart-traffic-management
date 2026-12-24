"""Self-contained pytest suite for scripts/mock_api_server.py.

Uses only the Python standard library and pytest (no cv2, PyYAML, Flask,
or YOLO weights required).
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.mock_api_server import (  # noqa: E402
    VALID_LANES,
    MockTrafficState,
    build_arg_parser,
    create_mock_server,
)


def _request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: Any = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    req_headers = dict(headers or {})
    data: bytes | None = raw_body
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body)


@pytest.fixture()
def mock_server() -> tuple[str, MockTrafficState]:
    server, state = create_mock_server(host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture()
def auth_mock_server() -> tuple[str, str]:
    api_key = "test-mock-api-key-123"
    server, _ = create_mock_server(host="127.0.0.1", port=0, api_key=api_key)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", api_key
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_health_endpoint(mock_server: tuple[str, MockTrafficState]) -> None:
    base_url, _ = mock_server
    status, data = _request_json(base_url, "/health")

    assert status == 200
    assert data["status"] == "ok"
    assert data["mode"] == "mock"
    assert isinstance(data["uptime_seconds"], (int, float))
    assert data["uptime_seconds"] >= 0.0


def test_stats_full_and_compact(mock_server: tuple[str, MockTrafficState]) -> None:
    base_url, _ = mock_server

    status, full = _request_json(base_url, "/api/stats")
    assert status == 200
    assert full["compact"] is False
    assert set(full["lane_counts"].keys()) == set(VALID_LANES)
    assert full["total_vehicles"] == sum(full["lane_counts"].values())
    assert full["congestion_level"] == "MODERATE"
    assert full["fps"] > 0
    assert "summary" in full
    assert full["summary"]["total_violations"] == 5

    status_compact, compact = _request_json(base_url, "/api/stats?compact=1")
    assert status_compact == 200
    assert compact["compact"] is True
    assert compact["lane_counts"] == full["lane_counts"]
    assert compact["congestion_level"] == full["congestion_level"]
    assert compact["fps"] == full["fps"]
    assert "summary" not in compact


def test_violations_filtering_and_validation(
    mock_server: tuple[str, MockTrafficState],
) -> None:
    base_url, _ = mock_server

    status, all_data = _request_json(base_url, "/api/violations")
    assert status == 200
    assert all_data["total"] == 5
    assert all_data["returned"] == 5
    assert len(all_data["violations"]) == 5

    status_limit, limited = _request_json(base_url, "/api/violations?limit=2")
    assert status_limit == 200
    assert limited["total"] == 5
    assert limited["returned"] == 2
    assert len(limited["violations"]) == 2

    status_lane, lane_data = _request_json(base_url, "/api/violations?lane=lane_1")
    assert status_lane == 200
    assert lane_data["total"] == 2
    assert lane_data["returned"] == 2
    assert all(item["lane"] == "lane_1" for item in lane_data["violations"])

    status_both, combined = _request_json(base_url, "/api/violations?lane=lane_1&limit=1")
    assert status_both == 200
    assert combined["total"] == 2
    assert combined["returned"] == 1
    assert combined["violations"][0]["lane"] == "lane_1"

    status_bad, err = _request_json(base_url, "/api/violations?limit=-1")
    assert status_bad == 400
    assert "error" in err

    status_nan, err_nan = _request_json(base_url, "/api/violations?limit=abc")
    assert status_nan == 400
    assert "error" in err_nan


def test_signals_and_override_state_transition(
    mock_server: tuple[str, MockTrafficState],
) -> None:
    base_url, _ = mock_server

    status, initial = _request_json(base_url, "/api/signals")
    assert status == 200
    assert initial["active_green_lane"] == "lane_1"
    assert initial["remaining_seconds"] == 30
    assert set(initial["lanes"].keys()) == set(VALID_LANES)
    assert initial["lanes"]["lane_1"]["state"] == "GREEN"
    assert initial["lanes"]["lane_3"]["state"] == "RED"

    override_status, overridden = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"lane": "lane_3", "duration": 45, "reason": "ambulance"},
    )
    assert override_status == 200
    assert overridden["status"] == "overridden"
    assert overridden["active_green_lane"] == "lane_3"
    assert overridden["remaining_seconds"] == 45
    assert overridden["override_count"] == 1
    assert overridden["last_override_reason"] == "ambulance"
    assert overridden["lanes"]["lane_3"]["state"] == "GREEN"
    assert overridden["lanes"]["lane_3"]["remaining_seconds"] == 45
    assert overridden["lanes"]["lane_1"]["state"] == "RED"
    assert overridden["lanes"]["lane_1"]["remaining_seconds"] == 0

    status_after, after = _request_json(base_url, "/api/signals")
    assert status_after == 200
    assert after["active_green_lane"] == "lane_3"
    assert after["remaining_seconds"] == 45
    assert after["lanes"]["lane_3"]["state"] == "GREEN"


def test_signal_override_validation_errors(
    mock_server: tuple[str, MockTrafficState],
) -> None:
    base_url, _ = mock_server

    # Invalid lane name
    status, data = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"lane": "lane_9"},
    )
    assert status == 400
    assert "error" in data

    # Missing lane field
    status, data = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"duration": 20},
    )
    assert status == 400
    assert "error" in data

    # Malformed JSON
    status, data = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        raw_body=b"{not-valid-json",
        headers={"Content-Type": "application/json"},
    )
    assert status == 400
    assert "error" in data

    # Non-object JSON
    status, data = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload=["lane_2"],
    )
    assert status == 400
    assert "error" in data

    # Invalid duration (boolean & out-of-range)
    for bad_duration in (True, 1, 999, "thirty"):
        status, data = _request_json(
            base_url,
            "/api/signal/override",
            method="POST",
            payload={"lane": "lane_2", "duration": bad_duration},
        )
        assert status == 400
        assert "error" in data


def test_api_key_enforcement(auth_mock_server: tuple[str, str]) -> None:
    base_url, api_key = auth_mock_server

    # Read endpoints remain accessible without X-API-Key
    get_status, _ = _request_json(base_url, "/health")
    assert get_status == 200

    # Missing X-API-Key -> 401
    status_missing, err_missing = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"lane": "lane_2"},
    )
    assert status_missing == 401
    assert err_missing["error"] == "unauthorized"

    # Wrong X-API-Key -> 401
    status_wrong, err_wrong = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"lane": "lane_2"},
        headers={"X-API-Key": "wrong-key"},
    )
    assert status_wrong == 401
    assert err_wrong["error"] == "unauthorized"

    # Valid X-API-Key -> 200
    status_ok, ok_data = _request_json(
        base_url,
        "/api/signal/override",
        method="POST",
        payload={"lane": "lane_2", "duration": 25},
        headers={"X-API-Key": api_key},
    )
    assert status_ok == 200
    assert ok_data["active_green_lane"] == "lane_2"
    assert ok_data["remaining_seconds"] == 25


def test_unknown_routes_return_404(mock_server: tuple[str, MockTrafficState]) -> None:
    base_url, _ = mock_server

    get_status, get_data = _request_json(base_url, "/api/does-not-exist")
    assert get_status == 404
    assert get_data["error"] == "not found"

    post_status, post_data = _request_json(
        base_url,
        "/api/unknown-mutation",
        method="POST",
        payload={},
    )
    assert post_status == 404
    assert post_data["error"] == "not found"


def test_concurrent_requests_thread_safety(
    mock_server: tuple[str, MockTrafficState],
) -> None:
    base_url, _ = mock_server

    def _worker(idx: int) -> int:
        lane = VALID_LANES[idx % len(VALID_LANES)]
        status, _ = _request_json(
            base_url,
            "/api/signal/override",
            method="POST",
            payload={"lane": lane, "duration": 20},
        )
        assert status == 200
        sig_status, sig = _request_json(base_url, "/api/signals")
        assert sig_status == 200
        assert sig["active_green_lane"] in VALID_LANES
        return status

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(16)))

    assert results == [200] * 16
    _, final_signals = _request_json(base_url, "/api/signals")
    assert final_signals["override_count"] == 16


def test_cli_arg_parser_defaults() -> None:
    parser = build_arg_parser()
    args = parser.parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 5050
    assert args.api_key is None
    assert args.verbose is False

    custom = parser.parse_args(["--host", "0.0.0.0", "--port", "8080", "--api-key", "secret"])
    assert custom.host == "0.0.0.0"
    assert custom.port == 8080
    assert custom.api_key == "secret"
