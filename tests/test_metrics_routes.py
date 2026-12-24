from __future__ import annotations

import json
import re
from pathlib import Path

from flask import Flask

from dashboard.metrics_routes import PROMETHEUS_CONTENT_TYPE, metrics_bp

ROOT = Path(__file__).resolve().parent.parent
MONITORING_DIR = ROOT / "deploy" / "monitoring"

_PROM_SAMPLE_RE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*"
    r'(?:\{[a-zA-Z_][a-zA-Z0-9_]*="(?:\\.|[^"\\])*"(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:\\.|[^"\\])*")*\})?'
    r" [+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)


def _assert_valid_prometheus_text(payload: str) -> None:
    assert payload.endswith("\n")
    lines = [line for line in payload.splitlines() if line.strip()]
    assert lines, "Prometheus payload must not be empty"
    for line in lines:
        if line.startswith("# HELP ") or line.startswith("# TYPE "):
            parts = line.split(" ", 3)
            assert len(parts) >= 4, f"Malformed comment line: {line!r}"
        else:
            assert _PROM_SAMPLE_RE.match(line), f"Invalid Prometheus sample line: {line!r}"


def test_metrics_requires_auth_by_default(client, monkeypatch):
    monkeypatch.delenv("TRAFFIC_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("TRAFFIC_METRICS_PUBLIC", raising=False)

    resp = client.get("/metrics")
    assert resp.status_code == 401
    assert resp.json["error"] == "authentication required"


def test_metrics_bearer_token_gating(client, monkeypatch):
    monkeypatch.setenv("TRAFFIC_METRICS_TOKEN", "super-secret-scrape-token")
    monkeypatch.delenv("TRAFFIC_METRICS_PUBLIC", raising=False)

    # Missing, wrong token, or wrong auth scheme are rejected.
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Basic super-secret-scrape-token"}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer "}).status_code == 401

    # Matching Bearer token succeeds with Prometheus content type.
    ok = client.get("/metrics", headers={"Authorization": "Bearer super-secret-scrape-token"})
    assert ok.status_code == 200
    assert ok.content_type == PROMETHEUS_CONTENT_TYPE
    assert ok.headers.get("Cache-Control") == "no-store"
    _assert_valid_prometheus_text(ok.get_data(as_text=True))


def test_metrics_empty_token_does_not_grant_access(client, monkeypatch):
    monkeypatch.setenv("TRAFFIC_METRICS_TOKEN", "")
    monkeypatch.delenv("TRAFFIC_METRICS_PUBLIC", raising=False)

    assert client.get("/metrics", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer anything"}).status_code == 401


def test_metrics_public_flag(client, monkeypatch):
    monkeypatch.delenv("TRAFFIC_METRICS_TOKEN", raising=False)
    monkeypatch.setenv("TRAFFIC_METRICS_PUBLIC", "0")
    assert client.get("/metrics").status_code == 401

    monkeypatch.setenv("TRAFFIC_METRICS_PUBLIC", "1")
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.content_type == PROMETHEUS_CONTENT_TYPE
    _assert_valid_prometheus_text(resp.get_data(as_text=True))


def test_metrics_allows_authenticated_session_and_api_key(client, admin_client, monkeypatch):
    monkeypatch.delenv("TRAFFIC_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("TRAFFIC_METRICS_PUBLIC", raising=False)

    session_resp = admin_client.get("/metrics")
    assert session_resp.status_code == 200
    assert session_resp.content_type == PROMETHEUS_CONTENT_TYPE

    api_key_resp = client.get("/metrics", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200
    assert api_key_resp.content_type == PROMETHEUS_CONTENT_TYPE


def test_metrics_exposes_required_families_and_values(client, app, monkeypatch):
    monkeypatch.setenv("TRAFFIC_METRICS_TOKEN", "metrics-tok")
    monkeypatch.delenv("TRAFFIC_METRICS_PUBLIC", raising=False)

    system = app.extensions["traffic"]["system"]
    system.latest_results = {
        "density": {
            "total_vehicles": 15,
            "lane_counts": {"north": 7, "south": 2, "east": 6, "west": 0},
            "density_levels": {
                "north": {"vehicle_count": 7, "level": "LIGHT"},
                "south": {"vehicle_count": 2, "level": "CLEAR"},
                "east": {"vehicle_count": 6, "level": "HEAVY"},
                "west": {"vehicle_count": 0, "level": "CLEAR"},
            },
        }
    }

    # Generate a couple of tracked HTTP requests first.
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/stats").status_code == 401

    resp = client.get("/metrics", headers={"Authorization": "Bearer metrics-tok"})
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    _assert_valid_prometheus_text(body)

    # Required metric families and HELP/TYPE headers.
    for metric_name, metric_type in (
        ("smart_traffic_uptime_seconds", "gauge"),
        ("smart_traffic_worker_running", "gauge"),
        ("smart_traffic_http_requests_total", "counter"),
        ("smart_traffic_lane_vehicles", "gauge"),
        ("smart_traffic_lane_density", "gauge"),
    ):
        assert f"# HELP {metric_name} " in body
        assert f"# TYPE {metric_name} {metric_type}" in body

    # Worker is stopped in test fixture (start_worker=False).
    assert "smart_traffic_worker_running 0\n" in body

    # HTTP request counters recorded prior requests by method and status.
    assert 'smart_traffic_http_requests_total{method="GET",status="200"} ' in body
    assert 'smart_traffic_http_requests_total{method="GET",status="401"} ' in body

    # Lane counts and density levels reflect latest snapshot.
    assert 'smart_traffic_lane_vehicles{lane="north"} 7\n' in body
    assert 'smart_traffic_lane_vehicles{lane="south"} 2\n' in body
    assert 'smart_traffic_lane_vehicles{lane="east"} 6\n' in body
    assert 'smart_traffic_lane_vehicles{lane="west"} 0\n' in body

    assert 'smart_traffic_lane_density{lane="north"} 1\n' in body
    assert 'smart_traffic_lane_density{lane="south"} 0\n' in body
    assert 'smart_traffic_lane_density{lane="east"} 3\n' in body
    assert 'smart_traffic_lane_density{lane="west"} 0\n' in body

    # Simulate worker running = True.
    monkeypatch.setattr(app.extensions["traffic"]["worker"], "status", lambda: {"running": True})
    resp2 = client.get("/metrics", headers={"Authorization": "Bearer metrics-tok"})
    assert resp2.status_code == 200
    assert "smart_traffic_worker_running 1\n" in resp2.get_data(as_text=True)


def test_metrics_blueprint_works_standalone(monkeypatch):
    """Blueprint stays safe even when registered on a bare Flask app without traffic extension."""
    monkeypatch.setenv("TRAFFIC_METRICS_PUBLIC", "1")
    bare_app = Flask(__name__)
    bare_app.register_blueprint(metrics_bp)

    @bare_app.route("/ping")
    def ping():
        return "pong", 200

    test_client = bare_app.test_client()
    assert test_client.get("/ping").status_code == 200

    resp = test_client.get("/metrics")
    assert resp.status_code == 200
    assert resp.content_type == PROMETHEUS_CONTENT_TYPE
    body = resp.get_data(as_text=True)
    _assert_valid_prometheus_text(body)
    assert "smart_traffic_uptime_seconds " in body
    assert "smart_traffic_worker_running 0\n" in body
    assert 'smart_traffic_http_requests_total{method="GET",status="200"} 1\n' in body


def test_prometheus_yml_is_valid_yaml():
    prom_path = MONITORING_DIR / "prometheus.yml"
    assert prom_path.is_file(), f"missing {prom_path}"
    raw = prom_path.read_text(encoding="utf-8")
    assert raw.strip()

    try:
        import yaml
    except ImportError:  # pragma: no cover
        yaml = None

    if yaml is not None:
        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict)
        assert "scrape_configs" in parsed
        assert isinstance(parsed["scrape_configs"], list) and len(parsed["scrape_configs"]) >= 1
        job = parsed["scrape_configs"][0]
        assert job.get("job_name")
        assert job.get("metrics_path") == "/metrics"
        assert job.get("static_configs")
    else:  # pragma: no cover
        assert "scrape_configs:" in raw
        assert "metrics_path: /metrics" in raw


def test_grafana_dashboard_is_valid_json():
    grafana_path = MONITORING_DIR / "grafana-dashboard.json"
    assert grafana_path.is_file(), f"missing {grafana_path}"
    parsed = json.loads(grafana_path.read_text(encoding="utf-8"))

    assert isinstance(parsed, dict)
    assert parsed.get("title")
    panels = parsed.get("panels")
    assert isinstance(panels, list) and len(panels) >= 4

    expressions = [
        target.get("expr", "")
        for panel in panels
        for target in panel.get("targets", [])
        if isinstance(target, dict)
    ]
    joined = "\n".join(expressions)
    for metric in (
        "smart_traffic_uptime_seconds",
        "smart_traffic_worker_running",
        "smart_traffic_lane_vehicles",
        "smart_traffic_lane_density",
        "smart_traffic_http_requests_total",
    ):
        assert metric in joined, f"Grafana dashboard missing panel expression for {metric}"
