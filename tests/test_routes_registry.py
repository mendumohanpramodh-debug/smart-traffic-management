"""Tests for blueprint registration, unprefixed endpoints, error handlers, and extensibility."""

from __future__ import annotations

import inspect

from flask import Blueprint, Flask, jsonify, url_for

import dashboard.routes as routes_registry
from dashboard.app import create_app

EXPECTED_ROUTES: dict[str, tuple[str, set[str]]] = {
    "login": ("/login", {"GET", "POST"}),
    "account_password": ("/account/password", {"POST"}),
    "logout": ("/logout", {"POST"}),
    "index": ("/", {"GET"}),
    "stream": ("/stream", {"GET"}),
    "snapshot": ("/snapshot.jpg", {"GET"}),
    "healthz": ("/healthz", {"GET"}),
    "readyz": ("/readyz", {"GET"}),
    "metrics": ("/metrics", {"GET"}),
    "api_purge": ("/api/purge", {"POST"}),
    "api_status": ("/api/status", {"GET"}),
    "api_stats": ("/api/stats", {"GET"}),
    "api_violations": ("/api/violations", {"GET"}),
    "api_violation_snapshot": ("/api/violations/<int:violation_id>/snapshot", {"GET"}),
    "api_violation_review": ("/api/violations/<int:violation_id>/review", {"PATCH"}),
    "api_violations_bulk_review": ("/api/violations/bulk-review", {"POST"}),
    "api_violations_export_csv": ("/api/violations/export.csv", {"GET"}),
    "api_violations_export_json": ("/api/violations/export.json", {"GET"}),
    "api_signals": ("/api/signals", {"GET"}),
    "api_override": ("/api/override", {"POST"}),
    "api_override_clear": ("/api/override/clear", {"POST"}),
    "api_alert_rules_list": ("/api/alerts/rules", {"GET"}),
    "api_alert_rules_create": ("/api/alerts/rules", {"POST"}),
    "api_alert_rules_update": ("/api/alerts/rules/<int:rule_id>", {"PATCH", "PUT"}),
    "api_alert_rules_delete": ("/api/alerts/rules/<int:rule_id>", {"DELETE"}),
    "api_alert_rules_test": ("/api/alerts/rules/<int:rule_id>/test", {"POST"}),
    "api_alert_deliveries": ("/api/alerts/deliveries", {"GET"}),
    "api_audit": ("/api/audit", {"GET"}),
    "api_users": ("/api/users", {"GET"}),
    "api_users_create": ("/api/users", {"POST"}),
    "upload": ("/upload", {"GET", "POST"}),
    "api_jobs": ("/api/jobs", {"GET"}),
    "api_job": ("/api/jobs/<job_id>", {"GET"}),
    "output_file": ("/output/<path:name>", {"GET"}),
}


def test_all_expected_routes_and_methods_are_registered_unprefixed(app):
    rules_by_endpoint = {
        rule.endpoint: (rule.rule, rule.methods - {"HEAD", "OPTIONS"})
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static"
    }
    assert set(rules_by_endpoint.keys()) == set(EXPECTED_ROUTES.keys())
    for endpoint, (expected_rule, expected_methods) in EXPECTED_ROUTES.items():
        actual_rule, actual_methods = rules_by_endpoint[endpoint]
        assert actual_rule == expected_rule
        assert actual_methods == expected_methods


def test_all_template_and_security_url_for_endpoints_resolve(app):
    with app.test_request_context("/"):
        assert url_for("index") == "/"
        assert url_for("login") == "/login"
        assert url_for("login", next="/upload") == "/login?next=/upload"
        assert url_for("logout") == "/logout"
        assert url_for("account_password") == "/account/password"
        assert url_for("stream") == "/stream"
        assert url_for("snapshot") == "/snapshot.jpg"
        assert url_for("upload") == "/upload"
        assert url_for("api_jobs") == "/api/jobs"
        assert url_for("api_job", job_id="abc123") == "/api/jobs/abc123"


def test_error_handlers_registered_for_all_expected_status_codes(app):
    handlers = app.error_handler_spec.get(None, {})
    for code in (401, 403, 404, 413, 500):
        assert code in handlers


def test_error_handlers_return_expected_responses(client):
    api_404 = client.get("/api/does-not-exist")
    assert api_404.status_code == 404
    assert api_404.get_json() == {"error": "not found"}

    html_404 = client.get("/does-not-exist")
    assert html_404.status_code == 404
    assert "Page not found." in html_404.get_data(as_text=True)


def test_create_app_signature_and_traffic_extension_keys_unchanged(app):
    sig = inspect.signature(create_app)
    assert list(sig.parameters.keys()) == ["config_path", "processor", "start_worker"]
    assert sig.parameters["config_path"].default is None
    assert sig.parameters["processor"].default is None
    assert sig.parameters["start_worker"].default is True

    expected_keys = {
        "config",
        "system",
        "worker",
        "worker_enabled",
        "alerts",
        "jobs",
        "users",
        "limiter",
        "max_stream_clients",
        "stream_semaphore",
        "started_at",
    }
    assert expected_keys.issubset(set(app.extensions["traffic"].keys()))


def test_adding_new_blueprint_via_registry_requires_no_app_factory_changes(monkeypatch):
    sample_bp = Blueprint("sample_ext", __name__)

    @sample_bp.route("/api/sample-ping")
    def sample_ping():
        return jsonify({"pong": True})

    monkeypatch.setattr(routes_registry, "BLUEPRINTS", (*routes_registry.BLUEPRINTS, sample_bp))
    test_app = Flask(__name__)
    routes_registry.register_routes(test_app)

    client = test_app.test_client()
    resp = client.get("/api/sample-ping")
    assert resp.status_code == 200
    assert resp.get_json() == {"pong": True}
