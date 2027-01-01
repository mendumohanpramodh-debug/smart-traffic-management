"""Deterministic localhost tests for scripts/webhook_mock_server.py."""

from __future__ import annotations

import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.webhook_mock_server import (  # noqa: E402
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookMockServer,
    build_arg_parser,
    compute_signature,
    main,
    verify_signature,
)


def _request(
    method: str,
    url: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url=url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, json.loads(raw) if raw else {}


def _signed_headers(
    body: bytes,
    secret: str,
    timestamp: str = "1735000000",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: compute_signature(body=body, secret=secret, timestamp=timestamp),
    }
    if extra:
        headers.update(extra)
    return headers


def test_valid_hmac_signed_post_recorded_and_accepted():
    secret = "traffic-webhook-secret"
    payload = {"event": "violation.detected", "lane": "north", "track_id": 42}
    body = json.dumps(payload).encode("utf-8")

    with WebhookMockServer(host="127.0.0.1", port=0, secret=secret, response_status=202) as server:
        status, resp = _request(
            "POST",
            server.webhook_url,
            body=body,
            headers=_signed_headers(body, secret, timestamp="1735000123", extra={"X-Event-Id": "evt-1"}),
        )

        assert status == 202
        assert resp["status"] == "ok"
        assert resp["signature_valid"] is True

        deliveries = server.deliveries
        assert len(deliveries) == 1
        record = deliveries[0]
        assert record["method"] == "POST"
        assert record["path"] == "/webhook"
        assert record["raw_body"] == body.decode("utf-8")
        assert record["json"] == payload
        assert record["signature_timestamp"] == "1735000123"
        assert record["signature_valid"] is True
        assert record["status_code"] == 202
        assert record["timestamp"]
        assert record["headers"]["X-Event-Id"] == "evt-1"


def test_invalid_signature_returns_401_and_records_failure():
    secret = "expected-secret"
    body = json.dumps({"event": "signal.changed", "phase": "GREEN"}).encode("utf-8")

    with WebhookMockServer(secret=secret) as server:
        # Wrong secret
        status_wrong, resp_wrong = _request(
            "POST",
            server.webhook_url,
            body=body,
            headers=_signed_headers(body, "wrong-secret", timestamp="1735000200"),
        )
        assert status_wrong == 401
        assert resp_wrong["error"] == "invalid_signature"

        # Tampered body with signature computed for original body
        tampered = json.dumps({"event": "signal.changed", "phase": "RED"}).encode("utf-8")
        status_tampered, _ = _request(
            "POST",
            server.webhook_url,
            body=tampered,
            headers=_signed_headers(body, secret, timestamp="1735000201"),
        )
        assert status_tampered == 401

        # Missing signature header entirely
        status_missing, _ = _request(
            "POST",
            server.webhook_url,
            body=body,
            headers={"Content-Type": "application/json", TIMESTAMP_HEADER: "1735000202"},
        )
        assert status_missing == 401

        # Missing timestamp header
        status_no_ts, _ = _request(
            "POST",
            server.webhook_url,
            body=body,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: compute_signature(body, secret, "1735000203"),
            },
        )
        assert status_no_ts == 401

        deliveries = server.deliveries
        assert len(deliveries) == 4
        assert all(d["signature_valid"] is False and d["status_code"] == 401 for d in deliveries)


def test_unsigned_mode_and_non_json_payload():
    raw_body = b"plain-text-heartbeat"
    with WebhookMockServer(secret=None, response_status=200) as server:
        status, resp = _request(
            "POST",
            server.webhook_url,
            body=raw_body,
            headers={"Content-Type": "text/plain"},
        )
        assert status == 200
        assert resp["signature_valid"] is None

        deliveries = server.deliveries
        assert len(deliveries) == 1
        assert deliveries[0]["raw_body"] == "plain-text-heartbeat"
        assert deliveries[0]["json"] is None
        assert deliveries[0]["signature_valid"] is None


def test_inspect_and_reset_endpoints():
    with WebhookMockServer() as server:
        server.queue_status_codes([503, 429])

        status1, _ = _request("POST", server.webhook_url, body=b'{"seq":1}')
        assert status1 == 503

        inspect_status, inspect_body = _request("GET", server.inspect_url)
        assert inspect_status == 200
        assert inspect_body["count"] == 1
        assert inspect_body["total_received"] == 1
        assert inspect_body["deliveries"][0]["json"] == {"seq": 1}
        assert inspect_body["deliveries"][0]["status_code"] == 503

        # Reset should clear deliveries AND clear the remaining queued 429 override.
        reset_status, reset_body = _request("POST", server.reset_url, body=b"")
        assert reset_status == 200
        assert reset_body == {"status": "reset", "count": 0}

        inspect_status2, inspect_body2 = _request("GET", server.inspect_url)
        assert inspect_status2 == 200
        assert inspect_body2["count"] == 0
        assert inspect_body2["total_received"] == 0
        assert inspect_body2["deliveries"] == []

        # Next delivery should receive the default 200, not the cleared 429.
        status2, _ = _request("POST", server.webhook_url, body=b'{"seq":2}')
        assert status2 == 200


def test_queued_transient_status_codes_transition_503_to_200():
    secret = "retry-secret"
    with WebhookMockServer(secret=secret, response_status=200) as server:
        server.queue_status_codes([503, 429])

        # Invalid signature should return 401 and NOT consume the queued 503.
        bad_body = b'{"attempt":0}'
        bad_status, _ = _request(
            "POST",
            server.webhook_url,
            body=bad_body,
            headers=_signed_headers(bad_body, "bad-secret"),
        )
        assert bad_status == 401

        statuses = []
        for attempt in range(1, 4):
            body = json.dumps({"attempt": attempt}).encode("utf-8")
            status, _ = _request(
                "POST",
                server.webhook_url,
                body=body,
                headers=_signed_headers(body, secret, timestamp=str(1735000300 + attempt)),
            )
            statuses.append(status)

        assert statuses == [503, 429, 200]


def test_bounded_max_records_drops_oldest_deliveries():
    with WebhookMockServer(max_records=3) as server:
        for idx in range(5):
            status, _ = _request(
                "POST",
                server.webhook_url,
                body=json.dumps({"index": idx}).encode("utf-8"),
            )
            assert status == 200

        inspect_status, snapshot = _request("GET", server.inspect_url)
        assert inspect_status == 200
        assert snapshot["count"] == 3
        assert snapshot["total_received"] == 5
        assert snapshot["max_records"] == 3
        assert [d["json"]["index"] for d in snapshot["deliveries"]] == [2, 3, 4]


def test_custom_webhook_path_and_404_for_unknown_paths():
    with WebhookMockServer(webhook_path="/events/traffic") as server:
        assert server.webhook_url.endswith("/events/traffic")

        ok_status, _ = _request("POST", server.webhook_url, body=b'{"ok":true}')
        assert ok_status == 200

        not_found_post, _ = _request("POST", f"{server.base_url}/webhook", body=b"{}")
        assert not_found_post == 404

        not_found_get, _ = _request("GET", f"{server.base_url}/unknown")
        assert not_found_get == 404


def test_clean_server_shutdown_releases_socket():
    server = WebhookMockServer(host="127.0.0.1", port=0)
    with server:
        port = server.port
        assert port > 0
        assert server.is_running
        status, _ = _request("GET", server.inspect_url)
        assert status == 200

    assert not server.is_running
    # Calling stop() again is idempotent.
    server.stop()

    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            pass


def test_verify_signature_helper_and_cli_validation(monkeypatch, capsys):
    body = b'{"hello":"world"}'
    sig = compute_signature(body, "s3cr3t", "1735000999")
    assert sig.startswith("v1=")
    assert verify_signature(body, "s3cr3t", "1735000999", sig) is True
    assert verify_signature(body, "s3cr3t", "1735000999", f"t=1735000999,{sig}") is True
    assert verify_signature(body, "s3cr3t", None, f"t=1735000999,{sig}") is True
    assert verify_signature(body, "s3cr3t", "1735000998", sig) is False

    parser = build_arg_parser()
    args = parser.parse_args(["--host", "127.0.0.1", "--port", "9090", "--secret-env", "MY_SECRET", "--status", "202"])
    assert args.host == "127.0.0.1"
    assert args.port == 9090
    assert args.secret_env == "MY_SECRET"
    assert args.status == 202

    monkeypatch.delenv("MISSING_WEBHOOK_SECRET", raising=False)
    exit_code = main(["--secret-env", "MISSING_WEBHOOK_SECRET"])
    assert exit_code == 2
    assert "MISSING_WEBHOOK_SECRET" in capsys.readouterr().err

    with pytest.raises(ValueError):
        WebhookMockServer(max_records=0)
    with pytest.raises(ValueError):
        WebhookMockServer(response_status=999)
