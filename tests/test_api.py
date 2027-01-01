from __future__ import annotations

import http.cookiejar
import io
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager

from werkzeug.serving import make_server

from core.security import hash_password
from tests.conftest import login, page_csrf


def test_health_and_readiness(client):
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json["status"] == "ok"

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json["database"] is True
    assert ready.json["detector"] is True


def test_json_preserves_insertion_order(app, client):
    assert app.json.sort_keys is False
    assert "JSON_SORT_KEYS" not in app.config

    ready = client.get("/readyz")
    assert ready.status_code == 200
    keys = list(json.loads(ready.get_data(as_text=True)).keys())
    assert keys == ["status", "detector", "worker", "database"]


def test_unauthenticated_access_is_challenged(client):
    root = client.get("/")
    assert root.status_code == 302
    assert "/login" in root.headers["Location"]

    api = client.get("/api/stats")
    assert api.status_code == 401
    assert api.json["error"] == "authentication required"


def test_login_rejects_bad_password(client, app):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "csrf_token": token},
    )
    assert response.status_code == 401
    assert "Invalid username or password" in response.get_data(as_text=True)
    assert app.extensions["traffic"]["system"].db.recent_audit()[0]["action"] == "login_failed"


def test_dashboard_and_json_apis(admin_client):
    page = admin_client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "Live intersection" in body
    assert "Adaptive signals" in body

    stats = admin_client.get("/api/stats")
    assert stats.status_code == 200
    for key in ("vehicles_current_frame", "lane_counts", "signal", "detector", "worker", "db"):
        assert key in stats.json

    assert admin_client.get("/api/violations").status_code == 200
    assert admin_client.get("/api/signals").status_code == 200
    assert admin_client.get("/api/audit").status_code == 200
    metrics = admin_client.get("/metrics")
    assert metrics.status_code == 200
    assert "traffic_worker_up" in metrics.get_data(as_text=True)


def test_metrics_supports_api_key(client):
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-API-Key": "wrong"}).status_code == 401
    response = client.get("/metrics", headers={"X-API-Key": "test-api-key"})
    assert response.status_code == 200
    assert "traffic_vehicles_current" in response.get_data(as_text=True)


def test_security_headers_are_set(client):
    response = client.get("/login")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert "HttpOnly" in response.headers.get("Set-Cookie", "HttpOnly")


def test_login_rate_limit(client):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    statuses = [
        client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": token},
        ).status_code
        for _ in range(6)
    ]
    assert statuses[-1] == 429


def test_operator_can_override_signal(admin_client):
    token = page_csrf(admin_client)
    denied = admin_client.post("/api/override", json={"lane": "north", "duration": 10})
    assert denied.status_code == 403

    response = admin_client.post(
        "/api/override",
        json={"lane": "north", "duration": 10, "reason": "test"},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200
    assert response.json["lane"] == "north"
    assert response.json["signals"]["signals"]["north"]["state"] == "GREEN"

    cleared = admin_client.post(
        "/api/override/clear",
        json={},
        headers={"X-CSRF-Token": token},
    )
    assert cleared.status_code == 200


def test_viewer_cannot_override(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer", hash_password("ViewerPass!123"), "viewer"
    )
    viewer = app.test_client()
    login(viewer, "viewer", "ViewerPass!123")
    assert viewer.get("/").status_code == 200
    response = viewer.post(
        "/api/override",
        json={"lane": "north"},
        headers={"X-CSRF-Token": page_csrf(viewer)},
    )
    assert response.status_code == 403


def test_admin_can_manage_users(admin_client):
    token = page_csrf(admin_client)
    created = admin_client.post(
        "/api/users",
        json={"username": "operator1", "password": "OperatorPass!123", "role": "operator"},
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201

    duplicate = admin_client.post(
        "/api/users",
        json={"username": "operator1", "password": "OperatorPass!123", "role": "operator"},
        headers={"X-CSRF-Token": token},
    )
    assert duplicate.status_code == 409

    weak = admin_client.post(
        "/api/users",
        json={"username": "weak", "password": "short", "role": "viewer"},
        headers={"X-CSRF-Token": token},
    )
    assert weak.status_code == 400

    listing = admin_client.get("/api/users")
    assert listing.status_code == 200
    assert any(user["username"] == "operator1" for user in listing.json["users"])


def test_user_can_change_own_password(admin_client, app):
    token = page_csrf(admin_client)
    wrong = admin_client.post(
        "/account/password",
        data={
            "current_password": "not-the-password",
            "new_password": "BrandNewPass!123",
            "confirm_password": "BrandNewPass!123",
            "csrf_token": token,
        },
    )
    assert wrong.status_code == 302
    assert "password=wrong" in wrong.headers["Location"]

    changed = admin_client.post(
        "/account/password",
        data={
            "current_password": "ChangeMe!123",
            "new_password": "BrandNewPass!123",
            "confirm_password": "BrandNewPass!123",
            "csrf_token": token,
        },
    )
    assert changed.status_code == 302
    assert "password=changed" in changed.headers["Location"]

    store = app.extensions["traffic"]["users"]
    assert store.authenticate("admin", "ChangeMe!123") is None
    assert store.authenticate("admin", "BrandNewPass!123")["role"] == "admin"


def test_upload_rejects_non_video(admin_client):
    token = page_csrf(admin_client)
    response = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"not really a video"), "notes.txt")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400

    fake = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"MP4 but not readable"), "fake.mp4")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert fake.status_code == 400
    assert "not a readable video" in fake.json["error"]


def test_upload_processes_video_and_serves_output(admin_client, tiny_video, app):
    token = page_csrf(admin_client)
    with tiny_video.open("rb") as handle:
        response = admin_client.post(
            "/upload",
            data={"video": (handle, "clip.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.json["job_id"]

    job = {}
    for _ in range(60):
        time.sleep(0.5)
        job = admin_client.get(f"/api/jobs/{job_id}").json
        if job["status"] in ("done", "error"):
            break
    assert job["status"] == "done", job
    result = job["result"]
    assert result["frames_total"] == 8
    # The configured upload detection interval is 2, so every second frame is inferred.
    assert result["frames_processed"] == 4
    assert result["output_url"].startswith("/output/")
    assert admin_client.get(result["output_url"]).status_code == 200
    uploads = app.extensions["traffic"]["system"].db.recent_uploads()
    assert uploads and uploads[0]["original_name"] == "clip.mp4"


def test_output_path_traversal_is_blocked(admin_client):
    assert admin_client.get("/output/../../config/system_config.json").status_code == 404
    assert admin_client.get("/output/%2e%2e%2fconfig%2fsystem_config.json").status_code == 404


def test_job_manager_bounds_concurrency_and_tracks_timestamps():
    import threading

    import pytest

    from dashboard.jobs import JobManager

    manager = JobManager(max_workers=1)
    first_started = threading.Event()
    release_first = threading.Event()
    active = 0
    max_active = 0
    lock = threading.Lock()

    def slow_job(idx: int):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            if idx == 0:
                first_started.set()
                release_first.wait(timeout=5.0)
            else:
                time.sleep(0.05)
            return {"idx": idx}
        finally:
            with lock:
                active -= 1

    try:
        j0 = manager.submit("clip0.mp4", lambda: slow_job(0))
        assert first_started.wait(timeout=5.0)
        j1 = manager.submit("clip1.mp4", lambda: slow_job(1))
        j2 = manager.submit("clip2.mp4", lambda: slow_job(2))

        snap0 = manager.get(j0)
        snap1 = manager.get(j1)
        snap2 = manager.get(j2)
        assert snap0["status"] == "running"
        assert snap0["started"] is not None
        assert snap0["finished"] is None
        assert snap1["status"] == "queued"
        assert snap1["started"] is None
        assert snap2["status"] == "queued"
        assert snap2["started"] is None

        release_first.set()
        for jid in (j0, j1, j2):
            for _ in range(100):
                if manager.get(jid)["status"] in ("done", "error"):
                    break
                time.sleep(0.02)

        assert max_active == 1
        for idx, jid in enumerate((j0, j1, j2)):
            snap = manager.get(jid)
            assert snap["status"] == "done"
            assert snap["result"] == {"idx": idx}
            assert snap["created"] <= snap["started"] <= snap["finished"]
    finally:
        manager.shutdown(wait=True)

    with pytest.raises(RuntimeError):
        manager.submit("after_shutdown.mp4", lambda: {})


def test_concurrent_uploads_respect_max_workers_and_queue(admin_client, tiny_video, app, monkeypatch):
    import threading

    token = page_csrf(admin_client)
    system = app.extensions["traffic"]["system"]
    first_entered = threading.Event()
    release_first = threading.Event()
    active = 0
    max_active = 0
    lock = threading.Lock()
    call_count = 0

    def fake_process(video_path: str, output_path: str | None = None, **kwargs):
        nonlocal active, max_active, call_count
        with lock:
            active += 1
            max_active = max(max_active, active)
            my_call = call_count
            call_count += 1
        try:
            if my_call == 0:
                first_entered.set()
                release_first.wait(timeout=5.0)
            else:
                time.sleep(0.05)
            return {
                "frames_total": 8,
                "frames_processed": 4,
                "detections_total": 2,
                "violations_total": 0,
                "peak_lane_counts": {"north": 1},
                "output_path": output_path,
                "detector": system.density_detector.model_info(),
                "last_results": {},
            }
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(system, "process_video_file", fake_process)

    job_ids = []
    for idx in range(3):
        with tiny_video.open("rb") as handle:
            resp = admin_client.post(
                "/upload",
                data={"video": (handle, f"clip_{idx}.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert resp.status_code == 202, resp.get_data(as_text=True)
        job_ids.append(resp.json["job_id"])
        if idx == 0:
            assert first_entered.wait(timeout=5.0)

    # While job 0 is running, jobs 1 and 2 must remain queued.
    j0 = admin_client.get(f"/api/jobs/{job_ids[0]}").json
    j1 = admin_client.get(f"/api/jobs/{job_ids[1]}").json
    j2 = admin_client.get(f"/api/jobs/{job_ids[2]}").json
    assert j0["status"] == "running"
    assert j1["status"] == "queued"
    assert j2["status"] == "queued"

    release_first.set()
    for jid in job_ids:
        job = {}
        for _ in range(100):
            job = admin_client.get(f"/api/jobs/{jid}").json
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        assert job["status"] == "done", job
        assert job["created"] <= job["started"] <= job["finished"]

    assert max_active == app.extensions["traffic"]["jobs"].max_workers == 1


def test_upload_page_file_input_is_keyboard_accessible(admin_client):
    page = admin_client.get("/upload")
    assert page.status_code == 200
    html = page.get_data(as_text=True)

    input_match = re.search(r'<input\b[^>]*\bid="video-input"[^>]*>', html)
    assert input_match is not None
    assert re.search(r'\bclass="[^"]*\bsr-only\b[^"]*"', input_match.group(0))
    assert re.search(
        r'<span\b[^>]*\bclass="[^"]*\bdrop-icon\b[^"]*"[^>]*\baria-hidden="true"[^>]*>',
        html,
    )

    css_resp = admin_client.get("/static/css/style.css")
    assert css_resp.status_code == 200
    css = css_resp.get_data(as_text=True)
    assert ".sr-only" in css
    assert ".dropzone:focus-within" in css
    assert not re.search(r"\.dropzone\s+input\s*\{[^}]*display\s*:\s*none", css)


def test_compact_stats_skips_db_summary_and_preserves_default(admin_client, client, app, monkeypatch):
    system = app.extensions["traffic"]["system"]
    system.db.log_violation("RED_LIGHT", lane_id="north", vehicle_class="car", confidence=0.88)

    default_resp = admin_client.get("/api/stats")
    assert default_resp.status_code == 200
    assert default_resp.headers["Cache-Control"] == "no-store"
    for key in ("window_hours", "violations", "signal_changes", "uploads", "violations_by_type", "average_lane_counts"):
        assert key in default_resp.json["db"]
    assert default_resp.json["db"]["violations"] == 1

    def fail_summary(*_args, **_kwargs):
        raise AssertionError("system.db.summary() must not be called in compact mode")

    monkeypatch.setattr(system.db, "summary", fail_summary)

    compact_resp = admin_client.get("/api/stats?compact=1")
    assert compact_resp.status_code == 200
    assert compact_resp.headers["Cache-Control"] == "no-store"
    assert compact_resp.json["db"]["violations"] == 1
    for key in ("vehicles_current_frame", "lane_counts", "density_levels", "signal", "detector", "worker"):
        assert key in compact_resp.json

    api_key_resp = client.get("/api/stats?compact=1", headers={"X-API-Key": "test-api-key"})
    assert api_key_resp.status_code == 200
    assert api_key_resp.json["db"]["violations"] == 1


def test_compact_violations_skips_snapshot_and_db_summary(admin_client, app, monkeypatch):
    system = app.extensions["traffic"]["system"]
    system.db.log_violation("FOOTPATH", lane_id="east", vehicle_class="motorcycle", confidence=0.92)

    default_resp = admin_client.get("/api/violations")
    assert default_resp.status_code == 200
    for key in ("helmet", "red_light", "footpath", "emergency", "emergency_status", "current", "recent", "totals"):
        assert key in default_resp.json
    assert len(default_resp.json["recent"]) == 1

    def fail_call(*_args, **_kwargs):
        raise AssertionError("must not be called in compact mode")

    monkeypatch.setattr(system, "snapshot", fail_call)
    monkeypatch.setattr(system.db, "summary", fail_call)

    compact_resp = admin_client.get("/api/violations?compact=1")
    assert compact_resp.status_code == 200
    assert compact_resp.headers["Cache-Control"] == "no-store"
    assert set(compact_resp.json.keys()) == {"recent"}
    assert len(compact_resp.json["recent"]) == 1
    assert compact_resp.json["recent"][0]["type"] == "FOOTPATH"


def test_audit_limit_parameter(admin_client, app):
    db = app.extensions["traffic"]["system"].db
    for idx in range(40):
        db.audit("admin", "admin", "test_event", f"entry-{idx}", "127.0.0.1")

    default_resp = admin_client.get("/api/audit")
    assert default_resp.status_code == 200
    assert len(default_resp.json["recent"]) >= 40

    limited = admin_client.get("/api/audit?limit=30")
    assert limited.status_code == 200
    assert len(limited.json["recent"]) == 30

    clamped_low = admin_client.get("/api/audit?limit=0")
    assert clamped_low.status_code == 200
    assert len(clamped_low.json["recent"]) == 1

    clamped_high = admin_client.get("/api/audit?limit=500")
    assert clamped_high.status_code == 200
    assert len(clamped_high.json["recent"]) <= 100

    invalid = admin_client.get("/api/audit?limit=not-a-number")
    assert invalid.status_code == 400
    assert "error" in invalid.json


def test_compact_endpoints_execute_fewer_sqlite_queries(admin_client, app, monkeypatch):
    db = app.extensions["traffic"]["system"].db
    original_connect = db._connect
    selects: list[str] = []

    monkeypatch.setattr(db, "_summary_cache_ttl", 0.0)
    db._invalidate_summary_cache()

    @contextmanager
    def traced_connect():
        with original_connect() as conn:
            conn.set_trace_callback(
                lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None
            )
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(db, "_connect", traced_connect)

    db._invalidate_summary_cache()
    selects.clear()
    assert admin_client.get("/api/stats").status_code == 200
    default_stats_queries = len(selects)

    selects.clear()
    assert admin_client.get("/api/stats?compact=1").status_code == 200
    compact_stats_queries = len(selects)

    # Each session-authenticated request runs 1 SELECT against sessions in addition to endpoint queries.
    # db.summary() runs 4 rollup SELECTs (plus 4 boundary SELECTs when not on an exact hour boundary).
    assert default_stats_queries in (5, 9)
    assert compact_stats_queries == 2
    assert compact_stats_queries < default_stats_queries

    db._invalidate_summary_cache()
    selects.clear()
    assert admin_client.get("/api/violations").status_code == 200
    default_violations_queries = len(selects)

    selects.clear()
    assert admin_client.get("/api/violations?compact=1").status_code == 200
    compact_violations_queries = len(selects)

    # 1 session SELECT + 1 query_violations COUNT SELECT (short-circuited when total == 0)
    # + 4 (or 8 with partial hour) db.summary() SELECTs.
    assert default_violations_queries in (6, 10)
    assert compact_violations_queries == 2
    assert compact_violations_queries < default_violations_queries


def test_stream_yields_once_per_unique_frame_and_skips_none(admin_client, app):
    system = app.extensions["traffic"]["system"]
    system.set_latest_jpeg(b"frame-1")

    response = admin_client.get("/stream", buffered=False)
    assert response.status_code == 200
    assert response.mimetype == "multipart/x-mixed-replace"

    chunks: list[bytes] = []
    chunk_event = threading.Event()
    stop_event = threading.Event()
    iterator = iter(response.response)

    def reader() -> None:
        try:
            for chunk in iterator:
                if stop_event.is_set():
                    break
                chunks.append(chunk)
                chunk_event.set()
        finally:
            response.close()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        assert chunk_event.wait(timeout=1.0), "expected initial frame"
        assert len(chunks) == 1
        assert b"frame-1" in chunks[0]

        # Pause for 1s without publishing a new frame: 0 duplicate chunks should be yielded.
        chunk_event.clear()
        time.sleep(1.05)
        assert len(chunks) == 1

        # set_latest_jpeg(None) updates the field without yielding empty chunks.
        system.set_latest_jpeg(None)
        assert system.latest_frame_jpeg is None
        time.sleep(0.1)
        assert len(chunks) == 1

        # Publishing a new unique frame wakes the stream and yields exactly one chunk.
        chunk_event.clear()
        system.set_latest_jpeg(b"frame-2")
        assert chunk_event.wait(timeout=1.0), "expected second frame"
        time.sleep(0.1)
        assert len(chunks) == 2
        assert b"frame-2" in chunks[1]
    finally:
        stop_event.set()
        system.set_latest_jpeg(b"frame-close")
        thread.join(timeout=2.0)
        assert not thread.is_alive()


def test_stream_caps_concurrent_clients_and_releases_slots(admin_client, app):
    system = app.extensions["traffic"]["system"]
    proc_cfg = app.extensions["traffic"]["config"]["processing"]
    limit = proc_cfg["max_concurrent_streams"]
    per_user = proc_cfg["max_streams_per_user"]
    assert limit == 4
    assert per_user == 2
    system.set_latest_jpeg(b"frame-cap")

    # Create additional viewer users so we can fill the global cap without hitting per-user 429.
    clients = [admin_client]
    extra_needed = (limit + per_user - 1) // per_user
    for idx in range(extra_needed):
        username = f"stream_cap_user_{idx}"
        system.db.create_user(username, hash_password("ViewerPass!123"), "viewer")
        client = app.test_client()
        login(client, username, "ViewerPass!123")
        clients.append(client)

    opened = []
    try:
        for idx in range(limit):
            client = clients[idx // per_user]
            resp = client.get("/stream", buffered=False)
            assert resp.status_code == 200
            opened.append(resp)

        # A fresh user beyond the global cap must be rejected with 503 + Retry-After.
        overflow_client = clients[-1]
        rejected = overflow_client.get("/stream", buffered=False)
        assert rejected.status_code == 503
        assert rejected.headers.get("Retry-After")
        rejected.close()

        # Closing an un-iterated stream releases its slot via call_on_close.
        opened.pop().close()
        reopened = overflow_client.get("/stream", buffered=False)
        assert reopened.status_code == 200
        # Iterating one chunk then closing exercises both finally and call_on_close idempotently.
        assert b"frame-cap" in next(iter(reopened.response))
        reopened.close()

        # Slot must be available again after idempotent close.
        reopened_again = overflow_client.get("/stream", buffered=False)
        assert reopened_again.status_code == 200
        opened.append(reopened_again)
    finally:
        for resp in opened:
            resp.close()


def test_healthz_stays_responsive_at_max_stream_concurrency(app):
    system = app.extensions["traffic"]["system"]
    proc_cfg = app.extensions["traffic"]["config"]["processing"]
    limit = proc_cfg["max_concurrent_streams"]
    per_user = proc_cfg["max_streams_per_user"]
    system.set_latest_jpeg(b"frame-live")

    extra_users = [(f"healthz_viewer_{idx}", "ViewerPass!123") for idx in range((limit + per_user - 1) // per_user)]
    for username, password in extra_users:
        system.db.create_user(username, hash_password(password), "viewer")

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{port}"

    def _logged_in_opener(username: str, password: str) -> urllib.request.OpenerDirector:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        login_html = opener.open(f"{base_url}/login", timeout=5).read().decode("utf-8")
        token = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        form = urllib.parse.urlencode(
            {"username": username, "password": password, "csrf_token": token}
        ).encode("utf-8")
        opener.open(urllib.request.Request(f"{base_url}/login", data=form), timeout=5).read()
        return opener

    streams = []
    try:
        openers = [_logged_in_opener("admin", "ChangeMe!123")]
        for username, password in extra_users:
            openers.append(_logged_in_opener(username, password))

        # Hold all max_concurrent_streams slots open concurrently across users.
        for idx in range(limit):
            conn = openers[idx // per_user].open(f"{base_url}/stream", timeout=5)
            assert conn.status == 200
            first_bytes = conn.read(len(b"--frame\r\nContent-Type: image/jpeg\r\n\r\nframe-live\r\n"))
            assert b"frame-live" in first_bytes
            streams.append(conn)

        # Next /stream request from a fresh user must fail fast with 503 + Retry-After.
        try:
            openers[-1].open(f"{base_url}/stream", timeout=5)
            raise AssertionError("expected HTTP 503 when all stream slots are occupied")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            assert exc.headers.get("Retry-After")
            exc.close()

        # /healthz must remain responsive (< 50 ms) while all stream slots are active.
        started = time.perf_counter()
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=2) as health_resp:
            elapsed = time.perf_counter() - started
            assert health_resp.status == 200
            payload = json.loads(health_resp.read().decode("utf-8"))
            assert payload["status"] == "ok"
        assert elapsed < 0.05, f"/healthz took {elapsed * 1000:.1f} ms (>= 50 ms)"
    finally:
        for conn in streams:
            conn.close()
        system.set_latest_jpeg(b"frame-shutdown")
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2.0)


def test_accessibility_attributes_on_templates(client, admin_client):
    login_html = client.get("/login").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in login_html

    index_html = admin_client.get("/").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in index_html
    assert '<span id="status-dot" class="dot" aria-hidden="true"></span>' in index_html
    for level in ("clear", "light", "moderate", "heavy", "congested"):
        assert f'<i class="swatch {level}" aria-hidden="true"></i>' in index_html

    upload_html = admin_client.get("/upload").get_data(as_text=True)
    assert '<span class="brand-mark" aria-hidden="true">' in upload_html
    assert '<span class="drop-icon" aria-hidden="true">' in upload_html
    assert 'id="progress-wrap"' in upload_html
    assert 'role="progressbar"' in upload_html
    assert 'aria-label="Video analysis progress"' in upload_html
    assert 'aria-valuemin="0"' in upload_html
    assert 'aria-valuemax="100"' in upload_html
    assert 'aria-valuenow="0"' in upload_html
    assert 'aria-valuetext="0%"' in upload_html
    assert 'id="recent-jobs-panel"' in upload_html
    assert 'id="recent-jobs-body"' in upload_html


def test_job_progress_fields_and_deep_copy_isolation(admin_client, app):
    jobs = app.extensions["traffic"]["jobs"]
    started = threading.Event()
    release = threading.Event()
    job_id = "progjob00001"

    def run():
        jobs.update_progress(job_id, 4, 10, 2)
        started.set()
        release.wait(timeout=5.0)
        return {
            "frames_total": 10,
            "frames_processed": 5,
            "detections_total": 12,
            "violations_total": 1,
            "output_url": "/output/annotated_prog.mp4",
        }

    jobs.submit("highway.mp4", run, meta={"username": "admin"}, job_id=job_id)
    assert started.wait(timeout=2.0)

    mid = admin_client.get(f"/api/jobs/{job_id}")
    assert mid.status_code == 200
    assert mid.json["status"] == "running"
    assert mid.json["progress"] == {
        "frames_done": 4,
        "frames_total": 10,
        "frames_processed": 2,
        "percent": 40,
    }

    # Mutating returned copies from get() and list() must not affect internal state.
    copy_one = jobs.get(job_id)
    copy_one["progress"]["percent"] = 999
    assert jobs.get(job_id)["progress"]["percent"] == 40
    listed = jobs.list()
    listed[0]["progress"]["frames_done"] = 999
    assert jobs.get(job_id)["progress"]["frames_done"] == 4

    release.set()
    final = {}
    for _ in range(40):
        time.sleep(0.05)
        final = admin_client.get(f"/api/jobs/{job_id}").json
        if final["status"] == "done":
            break
    assert final["status"] == "done"
    assert final["progress"] == {
        "frames_done": 10,
        "frames_total": 10,
        "frames_processed": 5,
        "percent": 100,
    }


def test_process_video_file_progress_and_zero_frame_count_fallback(app, tiny_video, tmp_path, monkeypatch):
    import cv2

    system = app.extensions["traffic"]["system"]
    jobs = app.extensions["traffic"]["jobs"]

    # Normal clip with known frame count reports real frame progress.
    seen: list[tuple[int, int | None, int]] = []
    out_known = tmp_path / "known_out.mp4"
    summary = system.process_video_file(
        str(tiny_video),
        str(out_known),
        detection_interval=2,
        progress_callback=lambda done, total, proc: seen.append((done, total, proc)),
    )
    assert summary["frames_total"] == 8
    assert summary["frames_processed"] == 4
    assert seen[0] == (0, 8, 0)
    assert seen[-1] == (8, 8, 4)
    assert len(seen) >= 5

    # Container reporting 0 frames switches progress to indeterminate (frames_total=None, percent=None)
    # while still updating live frames_done and frames_processed.
    real_capture = cv2.VideoCapture

    class ZeroCountCapture:
        def __init__(self, path):
            self._cap = real_capture(path)

        def isOpened(self):
            return self._cap.isOpened()

        def get(self, prop_id):
            if prop_id == cv2.CAP_PROP_FRAME_COUNT:
                return 0.0
            return self._cap.get(prop_id)

        def read(self):
            return self._cap.read()

        def release(self):
            return self._cap.release()

    monkeypatch.setattr(cv2, "VideoCapture", ZeroCountCapture)

    snapshots: list[dict] = []
    jid = "zerocount001"
    jobs._jobs[jid] = {
        "id": jid,
        "name": "stream.webm",
        "status": "running",
        "created": time.time(),
        "started": time.time(),
        "finished": None,
        "progress": {"frames_done": 0, "frames_total": None, "frames_processed": 0, "percent": 0},
        "result": None,
        "error": None,
        "meta": {},
    }

    def on_prog(done, total, proc):
        jobs.update_progress(jid, done, total, proc)
        snapshots.append(jobs.get(jid)["progress"])

    out_unknown = tmp_path / "unknown_out.mp4"
    summary2 = system.process_video_file(
        str(tiny_video),
        str(out_unknown),
        detection_interval=2,
        progress_callback=on_prog,
    )
    assert summary2["frames_total"] == 8
    assert snapshots[0] == {"frames_done": 0, "frames_total": None, "frames_processed": 0, "percent": None}
    assert snapshots[-1] == {"frames_done": 8, "frames_total": None, "frames_processed": 4, "percent": None}
    assert all(s["frames_total"] is None and s["percent"] is None for s in snapshots)


def test_api_jobs_role_enforcement_and_cache_control(admin_client, app):
    unauth = app.test_client().get("/api/jobs")
    assert unauth.status_code == 401

    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer_jobs", hash_password("ViewerPass!123"), "viewer")
    viewer = app.test_client()
    login(viewer, "viewer_jobs", "ViewerPass!123")
    assert viewer.get("/api/jobs").status_code == 403

    db.create_user("operator_jobs", hash_password("OperatorPass!123"), "operator")
    operator = app.test_client()
    login(operator, "operator_jobs", "OperatorPass!123")
    op_resp = operator.get("/api/jobs")
    assert op_resp.status_code == 200
    assert op_resp.headers["Cache-Control"] == "no-store"
    assert op_resp.json == {"jobs": []}

    admin_resp = admin_client.get("/api/jobs")
    assert admin_resp.status_code == 200
    assert admin_resp.headers["Cache-Control"] == "no-store"
    assert admin_client.get("/api/jobs?limit=invalid").status_code == 400


def test_api_jobs_merges_in_memory_and_persisted_history(admin_client, tiny_video, app):
    from pathlib import Path

    token = page_csrf(admin_client)
    system = app.extensions["traffic"]["system"]
    output_dir = Path(app.extensions["traffic"]["config"]["uploads"]["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    # Seed two persisted uploads as if created before a server restart:
    # one whose output file still exists on disk and one whose file was removed.
    existing_out = output_dir / "annotated_old_clip.mp4"
    existing_out.write_bytes(b"fake-mp4-bytes")
    system.db.log_upload(
        filename="old_clip.mp4",
        original_name="old_clip.mp4",
        frames=120,
        detections=45,
        violations=3,
        output_path=str(existing_out),
        username="admin",
    )
    system.db.log_upload(
        filename="deleted_clip.mp4",
        original_name="deleted_clip.mp4",
        frames=60,
        detections=10,
        violations=0,
        output_path=str(output_dir / "annotated_missing_clip.mp4"),
        username="admin",
    )

    # Upload a new clip so it exists in both JobManager and SQLite uploads table.
    with tiny_video.open("rb") as handle:
        resp = admin_client.post(
            "/upload",
            data={"video": (handle, "live_upload.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 202
    job_id = resp.json["job_id"]
    for _ in range(60):
        time.sleep(0.1)
        if admin_client.get(f"/api/jobs/{job_id}").json["status"] in ("done", "error"):
            break

    listing = admin_client.get("/api/jobs")
    assert listing.status_code == 200
    assert listing.headers["Cache-Control"] == "no-store"
    items = listing.json["jobs"]

    # Deduplicated: live_upload.mp4 appears once (not duplicated from SQLite).
    names = [item["name"] for item in items]
    assert names.count("live_upload.mp4") == 1
    assert "old_clip.mp4" in names
    assert "deleted_clip.mp4" in names
    # Sorted newest first: live_upload.mp4 is first.
    assert items[0]["id"] == job_id
    assert items[0]["progress"]["percent"] == 100
    assert items[0]["result"]["frames_processed"] == 4
    assert items[0]["result"]["output_url"].startswith("/output/")
    assert admin_client.get(items[0]["result"]["output_url"]).status_code == 200

    old_entry = next(item for item in items if item["name"] == "old_clip.mp4")
    assert old_entry["status"] == "done"
    assert old_entry["result"]["violations_total"] == 3
    assert old_entry["result"]["output_url"] == "/output/annotated_old_clip.mp4"
    assert admin_client.get(old_entry["result"]["output_url"]).status_code == 200

    missing_entry = next(item for item in items if item["name"] == "deleted_clip.mp4")
    assert missing_entry["status"] == "done"
    assert missing_entry["result"]["output_url"] is None

