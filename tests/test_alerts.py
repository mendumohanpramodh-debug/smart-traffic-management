"""Tests for the non-blocking webhook dispatcher, SSRF protection, signing, and admin UI/API."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest

from core.alerts import (
    ALERT_EVENTS,
    AlertDispatcher,
    WebhookURLError,
    serialize_webhook_rule,
    sign_payload,
    validate_webhook_url,
)
from core.config import redact
from core.db import Database
from core.security import hash_password
from dashboard.worker import LiveWorker
from main import SmartTrafficManagementSystem
from tests.conftest import login, page_csrf


def _start_mock_webhook_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/hook"


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# SSRF URL validation & secret masking
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://hooks.example.com/alert",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://127.0.0.1/hook",
        "http://127.0.0.1:8080/hook",
        "http://[::1]/hook",
        "http://[::ffff:127.0.0.1]/hook",
        "http://localhost/hook",
        "https://sub.localhost/hook",
        "http://10.0.0.5/hook",
        "http://172.16.0.1/hook",
        "http://192.168.1.10/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/hook",
        "https://user:pass@hooks.example.com/hook",
        "https://hooks.example.com/bad url",
    ],
)
def test_validate_webhook_url_blocks_ssrf_and_non_http_schemes(bad_url):
    with pytest.raises(WebhookURLError):
        validate_webhook_url(bad_url)


def test_validate_webhook_url_blocks_dns_resolving_to_private_ip():
    def fake_resolver(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port))]

    with pytest.raises(WebhookURLError, match="blocked IP"):
        validate_webhook_url("https://rebind.example.com/hook", resolver=fake_resolver)


def test_validate_webhook_url_allows_public_ip_and_public_dns():
    assert (
        validate_webhook_url("https://93.184.216.34/hook")
        == "https://93.184.216.34/hook"
    )

    def public_resolver(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    assert (
        validate_webhook_url(
            "https://hooks.example.com/alerts",
            require_dns=True,
            resolver=public_resolver,
        )
        == "https://hooks.example.com/alerts"
    )


def test_config_redact_masks_alert_secrets():
    cfg = {
        "security": {"secret_key": "s1", "api_key": "k1"},
        "alerts": {
            "signing_secret": "top-secret-signing-key",
            "rules": [{"name": "r1", "secret": "rule-secret"}],
        },
    }
    safe = redact(cfg)
    assert safe["alerts"]["signing_secret"] == "***"
    assert safe["alerts"]["rules"][0]["secret"] == "***"
    # Original must not be mutated
    assert cfg["alerts"]["signing_secret"] == "top-secret-signing-key"


def test_serialize_webhook_rule_masks_secret():
    serialized = serialize_webhook_rule(
        {
            "id": 1,
            "name": "Ops",
            "url": "https://hooks.example.com/a",
            "events": ["manual_override"],
            "cooldown_seconds": 30,
            "enabled": True,
            "secret": "my-real-secret",
        }
    )
    assert serialized["has_secret"] is True
    assert serialized["secret"] == "***"
    assert "my-real-secret" not in json.dumps(serialized)


# ---------------------------------------------------------------------------
# Dispatcher: signing, cooldown, retries, bounded queue, DB purge
# ---------------------------------------------------------------------------
def test_dispatcher_delivers_signed_payload_and_enforces_cooldown(tmp_path):
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "body": raw,
                    "json": json.loads(raw.decode("utf-8")),
                    "signature": self.headers.get("X-Traffic-Signature"),
                    "event": self.headers.get("X-Traffic-Event"),
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server, url = _start_mock_webhook_server(Handler)
    db = Database(tmp_path / "alerts.db")
    secret = "webhook-signing-secret-123"
    rule = db.create_webhook_rule(
        "Ops Pager",
        url,
        ["red_light_violation"],
        secret=secret,
        cooldown_seconds=60,
        enabled=True,
    )
    dispatcher = AlertDispatcher(db, allow_private_urls=True, backoff_seconds=0.01)
    dispatcher.start()
    try:
        # Emit three identical events inside the 60s cooldown window.
        assert dispatcher.emit(
            "red_light_violation", {"lane_id": "north", "violation_id": 1}
        )
        assert dispatcher.emit(
            "red_light_violation", {"lane_id": "north", "violation_id": 2}
        )
        assert dispatcher.emit(
            "red_light_violation", {"lane_id": "north", "violation_id": 3}
        )

        assert _wait_until(lambda: len(db.recent_webhook_deliveries()) == 1)
        time.sleep(0.2)
        # Cooldown suppresses duplicates so only 1 outbound delivery occurs.
        assert len(received) == 1
        assert len(db.recent_webhook_deliveries()) == 1

        req = received[0]
        expected_sig = (
            "sha256="
            + hmac.new(secret.encode("utf-8"), req["body"], hashlib.sha256).hexdigest()
        )
        assert req["signature"] == expected_sig
        assert req["signature"] == sign_payload(secret, req["body"])
        assert req["event"] == "red_light_violation"
        assert req["json"]["event"] == "red_light_violation"
        assert req["json"]["data"]["lane_id"] == "north"

        delivery = db.recent_webhook_deliveries()[0]
        assert delivery["rule_id"] == rule["id"]
        assert delivery["status"] == "delivered"
        assert delivery["http_status"] == 200
        assert delivery["attempts"] == 1
    finally:
        dispatcher.stop()
        server.shutdown()
        db.close()


def test_dispatcher_retries_three_times_on_500_and_logs_failure(tmp_path):
    attempts_seen = 0

    class FailingHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal attempts_seen
            attempts_seen += 1
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"server error")

        def log_message(self, *args):
            pass

    server, url = _start_mock_webhook_server(FailingHandler)
    db = Database(tmp_path / "retry.db")
    db.create_webhook_rule("Flaky Hook", url, ["manual_override"], cooldown_seconds=0)
    dispatcher = AlertDispatcher(
        db, allow_private_urls=True, max_retries=3, backoff_seconds=0.01
    )
    dispatcher.start()
    try:
        dispatcher.emit("manual_override", {"lane_id": "south", "operator": "admin"})
        assert _wait_until(lambda: len(db.recent_webhook_deliveries()) == 1)
        assert attempts_seen == 3
        delivery = db.recent_webhook_deliveries()[0]
        assert delivery["status"] == "failed"
        assert delivery["http_status"] == 500
        assert delivery["attempts"] == 3
        assert "500" in (delivery["error"] or "")
    finally:
        dispatcher.stop()
        server.shutdown()
        db.close()


def test_dispatcher_bounded_queue_drops_safely_without_blocking(tmp_path):
    db = Database(tmp_path / "queue.db")
    # Do not start worker thread so the queue stays full.
    dispatcher = AlertDispatcher(db, queue_size=2)
    assert dispatcher.emit("manual_override", {"n": 1}) is True
    assert dispatcher.emit("manual_override", {"n": 2}) is True
    started = time.perf_counter()
    assert dispatcher.emit("manual_override", {"n": 3}) is False
    elapsed = time.perf_counter() - started
    assert elapsed < 0.1
    stats = dispatcher.stats()
    assert stats["queued"] == 2
    assert stats["dropped_events"] == 1
    db.close()


def test_purge_older_than_removes_old_webhook_deliveries(tmp_path):
    db = Database(tmp_path / "purge.db")
    rule = db.create_webhook_rule(
        "Ops", "https://hooks.example.com/a", ["camera_disconnect"]
    )
    old_id = db.log_webhook_delivery(
        rule["id"],
        rule["name"],
        "camera_disconnect",
        rule["url"],
        "delivered",
        http_status=200,
    )
    new_id = db.log_webhook_delivery(
        rule["id"],
        rule["name"],
        "camera_disconnect",
        rule["url"],
        "failed",
        http_status=502,
        attempts=3,
        error="HTTP 502",
    )
    with db._connect() as conn:
        conn.execute(
            "UPDATE webhook_deliveries SET ts = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", old_id),
        )

    removed = db.purge_older_than(days=30)
    assert removed == 1
    remaining = db.recent_webhook_deliveries()
    assert [r["id"] for r in remaining] == [new_id]
    db.close()


# ---------------------------------------------------------------------------
# Event emission from all 4 sources + offline upload isolation
# ---------------------------------------------------------------------------
def test_event_sources_violations_emergency_and_worker_failures(config_dict):
    emitted: list[tuple[str, dict]] = []

    class RecordingDispatcher:
        def emit(self, event_type, data=None, *, source=None, dedup_key=None):
            emitted.append((event_type, dict(data or {})))
            return True

    system = SmartTrafficManagementSystem(
        config=config_dict,
        setup_logs=False,
        persist=True,
        alert_dispatcher=RecordingDispatcher(),
    )

    # 1. Red-light and footpath violations via _persist
    system._persist(
        {
            "density": {"lane_counts": {}, "density_levels": {}},
            "violations": {
                "red_light_violations": [
                    {
                        "lane_id": "south",
                        "vehicle_class": "car",
                        "confidence": 0.9,
                        "track_id": 1,
                    }
                ],
                "footpath_violations": [
                    {
                        "lane_id": "west",
                        "vehicle_class": "motorcycle",
                        "confidence": 0.85,
                        "track_id": 2,
                    }
                ],
            },
        }
    )
    event_names = [e[0] for e in emitted]
    assert "red_light_violation" in event_names
    assert "footpath_violation" in event_names

    # 2. Emergency vehicle preemption in process_frame
    emitted.clear()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    system.density_detector.detect = lambda f: []
    system.emergency_detector.analyze_emergency_situation = lambda f: {
        "emergency_vehicles": [
            {"type": "AMBULANCE", "center": (160, 120), "bbox": [100, 80, 220, 160]}
        ]
    }
    system.process_frame(frame)
    assert any(
        e[0] == "emergency_preemption" and e[1]["vehicle_type"] == "AMBULANCE"
        for e in emitted
    )

    # 3. Camera open failure in LiveWorker
    emitted.clear()
    worker = LiveWorker(
        system,
        source="/nonexistent/camera/stream.mp4",
        alert_dispatcher=system.alert_dispatcher,
    )
    assert worker._open() is None
    assert any(
        e[0] == "camera_disconnect" and e[1]["state"] == "open_failed" for e in emitted
    )


def test_offline_video_processing_emits_zero_alerts(config_dict, tiny_video):
    emitted: list[tuple[str, dict]] = []

    class RecordingDispatcher:
        def emit(self, event_type, data=None, *, source=None, dedup_key=None):
            emitted.append((event_type, dict(data or {})))
            return True

    system = SmartTrafficManagementSystem(
        config=config_dict,
        setup_logs=False,
        persist=True,
        alert_dispatcher=RecordingDispatcher(),
    )
    # Even if emergency detector triggers on offline frames, offline worker must not emit alerts.
    system.emergency_detector.analyze_emergency_situation = lambda f: {
        "emergency_vehicles": [
            {"type": "FIRE_TRUCK", "center": (160, 120), "bbox": [100, 80, 220, 160]}
        ]
    }
    summary = system.process_video_file(
        str(tiny_video), max_frames=3, detection_interval=1
    )
    assert summary["frames_processed"] >= 1
    assert emitted == []


# ---------------------------------------------------------------------------
# Admin API CRUD, RBAC, CSRF, SSRF HTTP 400, non-blocking override & audit
# ---------------------------------------------------------------------------
def test_webhook_api_rbac_csrf_and_ssrf_validation(app, admin_client):
    csrf = page_csrf(admin_client)

    # Missing CSRF rejected
    no_csrf = admin_client.post(
        "/api/alerts/rules",
        json={
            "name": "Ops",
            "url": "https://hooks.example.com/a",
            "events": ["manual_override"],
        },
    )
    assert no_csrf.status_code == 403

    # SSRF loopback/private/link-local rejected with HTTP 400
    for blocked in (
        "http://127.0.0.1:5000/hook",
        "http://10.0.0.1/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/hook",
        "ftp://hooks.example.com/hook",
    ):
        resp = admin_client.post(
            "/api/alerts/rules",
            headers={"X-CSRF-Token": csrf},
            json={"name": "Bad", "url": blocked, "events": ["manual_override"]},
        )
        assert resp.status_code == 400, (
            f"expected 400 for {blocked}, got {resp.status_code}"
        )

    # Create valid rule with signing secret
    created = admin_client.post(
        "/api/alerts/rules",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "Operations Pager",
            "url": "https://hooks.example.com/incidents",
            "events": ["emergency_preemption", "camera_disconnect"],
            "cooldown_seconds": 30,
            "secret": "super-secret-token",
        },
    )
    assert created.status_code == 201
    rule = created.json["rule"]
    assert rule["name"] == "Operations Pager"
    assert rule["has_secret"] is True
    assert rule["secret"] == "***"
    assert "super-secret-token" not in created.get_data(as_text=True)

    # List rules masks secret
    listed = admin_client.get("/api/alerts/rules")
    assert listed.status_code == 200
    assert len(listed.json["rules"]) == 1
    assert listed.json["rules"][0]["secret"] == "***"

    # Toggle enabled via PATCH
    toggled = admin_client.patch(
        f"/api/alerts/rules/{rule['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"enabled": False},
    )
    assert toggled.status_code == 200
    assert toggled.json["rule"]["enabled"] is False

    # Delete rule
    deleted = admin_client.delete(
        f"/api/alerts/rules/{rule['id']}",
        headers={"X-CSRF-Token": csrf},
    )
    assert deleted.status_code == 200
    assert admin_client.get("/api/alerts/rules").json["rules"] == []

    # Audit log recorded create, update, delete
    audit_actions = [
        row["action"] for row in app.extensions["traffic"]["system"].db.recent_audit(20)
    ]
    assert "webhook_rule_create" in audit_actions
    assert "webhook_rule_update" in audit_actions
    assert "webhook_rule_delete" in audit_actions

    # Operator and viewer receive 403 on alert endpoints
    db = app.extensions["traffic"]["system"].db
    db.create_user("op1", hash_password("OperatorPass!123"), "operator")
    op_client = app.test_client()
    login(op_client, "op1", "OperatorPass!123")
    assert op_client.get("/api/alerts/rules").status_code == 403
    assert op_client.get("/api/alerts/deliveries").status_code == 403


def test_override_is_non_blocking_when_webhook_times_out_and_logs_failure(
    app, admin_client
):
    # Slow server that stalls longer than the webhook timeout.
    unblock = threading.Event()

    class SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            unblock.wait(timeout=3.0)
            self.send_response(504)
            self.end_headers()

        def log_message(self, *args):
            pass

    server, url = _start_mock_webhook_server(SlowHandler)
    alerts = app.extensions["traffic"]["alerts"]
    alerts.allow_private_urls = True
    alerts.timeout_seconds = 0.2
    alerts.backoff_seconds = 0.01
    alerts.max_retries = 2

    csrf = page_csrf(admin_client)
    try:
        create_resp = admin_client.post(
            "/api/alerts/rules",
            headers={"X-CSRF-Token": csrf},
            json={
                "name": "Slow Pager",
                "url": url,
                "events": ["manual_override"],
                "cooldown_seconds": 0,
            },
        )
        assert create_resp.status_code == 201

        # /api/override must return immediately without waiting for webhook timeout.
        started = time.perf_counter()
        ov = admin_client.post(
            "/api/override",
            headers={"X-CSRF-Token": csrf},
            json={"lane": "north", "duration": 20, "reason": "non-blocking test"},
        )
        elapsed = time.perf_counter() - started
        assert ov.status_code == 200
        assert elapsed < 0.2

        # Failed delivery eventually appears in delivery log.
        assert _wait_until(
            lambda: len(admin_client.get("/api/alerts/deliveries").json["recent"]) >= 1,
            timeout=4.0,
        )
        delivery = admin_client.get("/api/alerts/deliveries").json["recent"][0]
        assert delivery["status"] == "failed"
        assert delivery["event_type"] == "manual_override"
        assert delivery["attempts"] == 2
    finally:
        unblock.set()
        server.shutdown()


def test_send_test_endpoint_delivers_and_records_history(app, admin_client):
    received: list[dict] = []

    class OkHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "body": json.loads(raw.decode("utf-8")),
                    "sig": self.headers.get("X-Traffic-Signature"),
                }
            )
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server, url = _start_mock_webhook_server(OkHandler)
    alerts = app.extensions["traffic"]["alerts"]
    alerts.allow_private_urls = True
    csrf = page_csrf(admin_client)
    try:
        rule_id = admin_client.post(
            "/api/alerts/rules",
            headers={"X-CSRF-Token": csrf},
            json={
                "name": "Test Target",
                "url": url,
                "events": list(ALERT_EVENTS),
                "secret": "test-secret",
            },
        ).json["rule"]["id"]

        resp = admin_client.post(
            f"/api/alerts/rules/{rule_id}/test",
            headers={"X-CSRF-Token": csrf},
            json={},
        )
        assert resp.status_code == 200
        delivery = resp.json["delivery"]
        assert delivery["status"] == "delivered"
        assert delivery["http_status"] == 200
        assert delivery["event_type"] == "test"
        assert len(received) == 1
        assert received[0]["body"]["event"] == "test"
        assert received[0]["sig"].startswith("sha256=")
    finally:
        server.shutdown()


def test_dashboard_renders_alerts_panel_for_admin_only_and_browser_toggle_for_all(
    app, admin_client
):
    admin_html = admin_client.get("/").get_data(as_text=True)
    assert 'id="toggle-browser-alerts"' in admin_html
    assert 'id="alerts"' in admin_html
    assert 'id="webhook-rule-form"' in admin_html
    assert 'id="webhook-deliveries-body"' in admin_html

    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer2", hash_password("ViewerPass!123"), "viewer")
    viewer_client = app.test_client()
    login(viewer_client, "viewer2", "ViewerPass!123")
    viewer_html = viewer_client.get("/").get_data(as_text=True)
    assert 'id="toggle-browser-alerts"' in viewer_html
    assert 'id="webhook-rule-form"' not in viewer_html
