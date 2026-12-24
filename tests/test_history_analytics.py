"""Tests for historical analytics queries, CSV/JSON exports, #db-events, and dashboard UI."""

from __future__ import annotations

import csv
import io
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from werkzeug.serving import make_server

from core.db import Database
from core.security import hash_password
from tests.conftest import login


def _insert_metric(db: Database, ts: str, lane_id: str, count: int, density: str = "LIGHT") -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            (ts, lane_id, count, density),
        )


def _insert_signal(
    db: Database,
    ts: str,
    lane_id: str,
    prev_state: str,
    new_state: str,
    reason: str = "adaptive",
    duration: float | None = 15.0,
) -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)",
            (ts, lane_id, prev_state, new_state, reason, duration),
        )


def test_metrics_history_presets_and_custom_utc_ranges(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    t_recent = (now - timedelta(minutes=20)).isoformat(timespec="seconds")
    peak_hour_start = now - timedelta(hours=2)
    t_peak_a = (peak_hour_start + timedelta(minutes=10)).isoformat(timespec="seconds")
    t_peak_b = (peak_hour_start + timedelta(minutes=25)).isoformat(timespec="seconds")
    t_old = (now - timedelta(days=3)).isoformat(timespec="seconds")

    _insert_metric(db, t_recent, "north", 4, "LIGHT")
    _insert_metric(db, t_recent, "east", 2, "CLEAR")
    _insert_metric(db, t_peak_a, "north", 12, "HEAVY")
    _insert_metric(db, t_peak_b, "north", 16, "CONGESTED")
    _insert_metric(db, t_peak_a, "east", 6, "MODERATE")
    _insert_metric(db, t_old, "south", 9, "MODERATE")

    for preset in ("1h", "6h", "24h", "7d"):
        resp = admin_client.get(f"/api/metrics/history?range={preset}")
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "no-store"
        data = resp.json
        assert data["range"] == preset
        assert "buckets" in data and "series" in data and "summary" in data

    resp_24h = admin_client.get("/api/metrics/history?range=24h")
    summary_24h = resp_24h.json["summary"]
    assert summary_24h["total_samples"] == 5
    assert summary_24h["peak_hour"] is not None
    assert summary_24h["peak_hour"]["hour"] == (now - timedelta(hours=2)).isoformat(timespec="seconds")
    assert summary_24h["by_lane"]["north"]["max_count"] == 16
    assert summary_24h["by_lane"]["north"]["avg_count"] == pytest.approx((4 + 12 + 16) / 3, abs=0.05)

    # 7d includes the 3-day-old south metric
    resp_7d = admin_client.get("/api/metrics/history?range=7d")
    assert resp_7d.json["summary"]["total_samples"] == 6
    assert "south" in resp_7d.json["summary"]["by_lane"]

    # Custom UTC range using Z suffix
    start_z = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_z = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    custom = admin_client.get(f"/api/metrics/history?start={start_z}&end={end_z}")
    assert custom.status_code == 200
    assert custom.json["range"] == "custom"
    assert custom.json["summary"]["total_samples"] == 3

    # JSON download mode sets attachment header
    dl = admin_client.get("/api/metrics/history?range=24h&download=1")
    assert dl.status_code == 200
    assert "attachment;" in dl.headers["Content-Disposition"]
    assert ".json" in dl.headers["Content-Disposition"]


def test_metrics_history_rejects_invalid_parameters(admin_client):
    bad_urls = [
        "/api/metrics/history?range=30d",
        "/api/metrics/history?range=",
        "/api/metrics/history?start=2026-01-01T00:00:00Z",
        "/api/metrics/history?end=2026-01-01T00:00:00Z",
        "/api/metrics/history?start=not-a-date&end=2026-01-01T00:00:00Z",
        "/api/metrics/history?start=2026-01-02T00:00:00Z&end=2026-01-01T00:00:00Z",
        "/api/metrics/history?start=2026-01-01T00:00:00Z&end=2026-01-01T00:00:00Z",
        "/api/metrics/export.csv?range=invalid",
        "/api/signals/export.csv?start=bad&end=worse",
        "/api/signals?range=invalid",
        "/api/signals?limit=0",
        "/api/signals?limit=abc",
    ]
    for url in bad_urls:
        resp = admin_client.get(url)
        assert resp.status_code == 400, f"expected 400 for {url}, got {resp.status_code}"
        assert "error" in resp.json


def test_csv_exports_filter_range_and_sanitize_formula_injection(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(minutes=10)).isoformat(timespec="seconds")
    old_ts = (now - timedelta(days=5)).isoformat(timespec="seconds")

    _insert_metric(db, recent_ts, "=SUM(A1:A2)", 7, "+HEAVY")
    _insert_metric(db, recent_ts, "-north", 3, "@CLEAR")
    _insert_metric(db, old_ts, "south", 9, "MODERATE")

    _insert_signal(db, recent_ts, "north", "RED", "GREEN", "=CMD|' /C calc'!A0", 12.5)
    _insert_signal(db, recent_ts, "east", "+GREEN", "-RED", "@operator", 8.0)
    _insert_signal(db, old_ts, "west", "RED", "GREEN", "old event", 10.0)

    # Metrics CSV for 1h should include only recent rows and sanitize formula prefixes
    m_resp = admin_client.get("/api/metrics/export.csv?range=1h")
    assert m_resp.status_code == 200
    assert m_resp.mimetype == "text/csv"
    assert m_resp.headers["Cache-Control"] == "no-store"
    assert "attachment;" in m_resp.headers["Content-Disposition"]
    assert ".csv" in m_resp.headers["Content-Disposition"]

    m_rows = list(csv.reader(io.StringIO(m_resp.get_data(as_text=True))))
    assert m_rows[0] == ["ts", "lane_id", "vehicle_count", "density_level"]
    assert len(m_rows) == 3  # header + 2 recent rows
    assert m_rows[1][1] == "'=SUM(A1:A2)"
    assert m_rows[1][2] == "7"
    assert m_rows[1][3] == "'+HEAVY"
    assert m_rows[2][1] == "'-north"
    assert m_rows[2][3] == "'@CLEAR"

    # Signals CSV for 1h should include only recent rows and sanitize formula prefixes
    s_resp = admin_client.get("/api/signals/export.csv?range=1h")
    assert s_resp.status_code == 200
    assert s_resp.mimetype == "text/csv"
    assert s_resp.headers["Cache-Control"] == "no-store"
    assert "attachment;" in s_resp.headers["Content-Disposition"]

    s_rows = list(csv.reader(io.StringIO(s_resp.get_data(as_text=True))))
    assert s_rows[0] == ["ts", "lane_id", "previous_state", "new_state", "reason", "duration"]
    assert len(s_rows) == 3  # header + 2 recent rows
    assert s_rows[1][4] == "'=CMD|' /C calc'!A0"
    assert s_rows[2][2] == "'+GREEN"
    assert s_rows[2][3] == "'-RED"
    assert s_rows[2][4] == "'@operator"

    # Limit parameter bounds exported rows
    limited = admin_client.get("/api/metrics/export.csv?range=7d&limit=1")
    assert limited.status_code == 200
    assert len(list(csv.reader(io.StringIO(limited.get_data(as_text=True))))) == 2


def test_signals_time_range_filtering_and_json_download(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    now = datetime.now(timezone.utc)
    _insert_signal(db, (now - timedelta(minutes=15)).isoformat(timespec="seconds"), "north", "RED", "GREEN", "demand", 14.0)
    _insert_signal(db, (now - timedelta(hours=10)).isoformat(timespec="seconds"), "south", "GREEN", "YELLOW", "max green", 3.0)

    r_1h = admin_client.get("/api/signals?range=1h")
    assert r_1h.status_code == 200
    assert r_1h.json["range"] == "1h"
    assert r_1h.json["total"] == 1
    assert len(r_1h.json["recent"]) == 1
    assert r_1h.json["recent"][0]["lane_id"] == "north"

    r_24h = admin_client.get("/api/signals?range=24h&download=1")
    assert r_24h.status_code == 200
    assert r_24h.json["total"] == 2
    assert "attachment;" in r_24h.headers["Content-Disposition"]
    assert ".json" in r_24h.headers["Content-Disposition"]


def test_auth_and_roles_for_history_and_export_endpoints(client, app):
    endpoints = [
        "/api/metrics/history",
        "/api/metrics/export.csv",
        "/api/signals/export.csv",
        "/api/signals?range=24h",
    ]
    for url in endpoints:
        unauth = client.get(url)
        assert unauth.status_code == 401, f"expected 401 for unauthenticated {url}"

    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer_hist", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator_hist", hash_password("OperatorPass!123"), "operator")

    for username, password in (
        ("viewer_hist", "ViewerPass!123"),
        ("operator_hist", "OperatorPass!123"),
        ("admin", "ChangeMe!123"),
    ):
        user_client = app.test_client()
        login(user_client, username, password)
        for url in endpoints:
            resp = user_client.get(url)
            assert resp.status_code == 200, f"{username} should access {url}, got {resp.status_code}"
            assert resp.headers["Cache-Control"] == "no-store"


def test_compact_stats_includes_signal_changes_for_db_events(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.9)
    db.log_signal_event("north", "GREEN", previous_state="RED", reason="adaptive", duration=10.0)
    db.log_signal_event("north", "YELLOW", previous_state="GREEN", reason="switch", duration=3.0)

    compact = admin_client.get("/api/stats?compact=1")
    assert compact.status_code == 200
    assert compact.json["db"]["violations"] == 1
    assert compact.json["db"]["signal_changes"] == 2


def test_seven_day_history_query_performance_under_500ms(tmp_path):
    """Verify 7-day SQLite dataset (48k+ rows) queries well within the 500 ms budget."""
    db = Database(tmp_path / "perf.db")
    end_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start_dt = end_dt - timedelta(days=7)

    # Insert 12,000 timestamps * 4 lanes = 48,000 rows spanning 7 days
    rows = []
    step = timedelta(seconds=50)
    cur = start_dt
    lanes = ("north", "east", "south", "west")
    idx = 0
    while cur <= end_dt:
        ts = cur.isoformat(timespec="seconds")
        for lane_i, lane in enumerate(lanes):
            rows.append((ts, lane, (idx + lane_i * 3) % 15, "LIGHT"))
        cur += step
        idx += 1

    with db._connect() as conn:
        conn.executemany(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            rows,
        )

    started = time.perf_counter()
    result = db.lane_metrics_history(
        start_dt.isoformat(timespec="seconds"),
        end_dt.isoformat(timespec="seconds"),
        3600,
        lanes=list(lanes),
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert result["summary"]["total_samples"] == len(rows)
    assert result["summary"]["peak_hour"] is not None
    assert elapsed_ms < 500.0, f"7d history query took {elapsed_ms:.1f} ms (>= 500 ms)"
    db.close()


def test_historical_analytics_ui_zero_csp_and_distinct_db_events(app):
    sync_api = pytest.importorskip("playwright.sync_api")

    db = app.extensions["traffic"]["system"].db
    now = datetime.now(timezone.utc)
    db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.91)
    for idx in range(5):
        ts = (now - timedelta(minutes=10 * (idx + 1))).isoformat(timespec="seconds")
        _insert_metric(db, ts, "north", 6 + idx, "MODERATE")
        _insert_metric(db, ts, "east", 3 + (idx % 3), "LIGHT")
        _insert_metric(db, ts, "south", 4 + (idx % 2), "LIGHT")
        _insert_metric(db, ts, "west", 2 + idx, "CLEAR")
    _insert_signal(db, (now - timedelta(minutes=12)).isoformat(timespec="seconds"), "north", "RED", "GREEN", "demand spike", 18.0)
    _insert_signal(db, (now - timedelta(minutes=5)).isoformat(timespec="seconds"), "north", "GREEN", "YELLOW", "max green", 3.0)

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        with sync_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except Exception as exc:  # pragma: no cover
                pytest.skip(f"Playwright Chromium unavailable: {exc}")

            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                csp_errors: list[str] = []
                external_requests: list[str] = []

                page.on(
                    "console",
                    lambda msg: csp_errors.append(msg.text)
                    if "Content Security Policy" in msg.text or "CSP" in msg.text
                    else None,
                )
                page.on(
                    "request",
                    lambda req: external_requests.append(req.url)
                    if not req.url.startswith(base_url) and not req.url.startswith("data:")
                    else None,
                )

                page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")

                # Wait for SVG trend chart, signal history table, and Snapshot #db-events
                page.wait_for_selector("#history-chart svg.trend-svg")
                page.wait_for_function(
                    "() => document.querySelector('#signals-history-body').textContent.includes('demand spike')"
                )
                page.wait_for_function(
                    "() => document.querySelector('#db-events').textContent.trim() === '3'"
                )

                assert page.text_content("#kpi-violations").strip() == "1"
                assert page.text_content("#db-events").strip() == "3"

                # Switch to 1h range and verify export links update
                page.click('.history-range-btn[data-range="1h"]')
                page.wait_for_function(
                    "() => document.querySelector('#history-range-badge').textContent.trim() === '1h'"
                )
                assert page.get_attribute("#export-metrics-csv", "href") == "/api/metrics/export.csv?range=1h"
                assert page.get_attribute("#export-signals-csv", "href") == "/api/signals/export.csv?range=1h"
                assert page.get_attribute("#export-metrics-json", "href") == "/api/metrics/history?range=1h&download=1"
                assert page.get_attribute("#export-signals-json", "href") == "/api/signals?range=1h&download=1"

                assert csp_errors == [], f"CSP errors detected: {csp_errors}"
                assert external_requests == [], f"External requests detected: {external_requests}"
            finally:
                browser.close()
    finally:
        server.shutdown()
