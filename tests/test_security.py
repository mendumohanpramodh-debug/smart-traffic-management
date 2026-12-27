from __future__ import annotations

import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

import pytest
from flask import session

from core import security
from core.db import Database
from core.security import (
    RateLimiter,
    UserStore,
    client_ip,
    current_user,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from dashboard.app import _safe_next, create_app
from tests.conftest import ROOT, base_config, login, page_csrf


def test_password_hash_roundtrip():
    digest = hash_password("correct horse battery staple")
    assert digest != "correct horse battery staple"
    assert verify_password(digest, "correct horse battery staple")
    assert not verify_password(digest, "wrong password")
    assert not verify_password("garbage", "anything")


def test_role_hierarchy():
    assert role_allows("admin", "viewer")
    assert role_allows("admin", "operator")
    assert role_allows("operator", "viewer")
    assert not role_allows("viewer", "operator")
    assert not role_allows(None, "viewer")
    assert role_allows("viewer", None)


def test_rate_limiter_window():
    limiter = RateLimiter()
    for _ in range(3):
        assert limiter.allow("ip", limit=3, window_seconds=60)
    assert not limiter.allow("ip", limit=3, window_seconds=60)
    limiter.reset("ip")
    assert limiter.allow("ip", limit=3, window_seconds=60)


def test_rate_limiter_evicts_expired_keys_and_respects_distinct_windows(monkeypatch):
    import core.security as security_mod

    clock = [1000.0]
    monkeypatch.setattr(security_mod.time, "monotonic", lambda: clock[0])

    limiter = RateLimiter(sweep_interval=60.0, max_entries=100)
    assert limiter.allow("upload:10.0.0.1", limit=10, window_seconds=3600)
    clock[0] = 1010.0
    assert limiter.allow("login:10.0.0.1", limit=5, window_seconds=300)

    # After 305s, login:10.0.0.1 is expired while upload:10.0.0.1 (3600s) is still active.
    clock[0] = 1315.0
    assert limiter.allow("login:10.0.0.2", limit=5, window_seconds=300)
    assert "login:10.0.0.1" not in limiter._hits
    assert "login:10.0.0.1" not in limiter._expires
    assert "upload:10.0.0.1" in limiter._hits
    assert "upload:10.0.0.1" in limiter._expires

    # After 3600s, upload:10.0.0.1 is also swept.
    clock[0] = 4600.0
    assert limiter.allow("login:10.0.0.3", limit=5, window_seconds=300)
    assert set(limiter._hits.keys()) == {"login:10.0.0.3"}
    assert set(limiter._expires.keys()) == {"login:10.0.0.3"}

    # reset() clears both maps.
    limiter.reset("login:10.0.0.3")
    assert limiter._hits == {}
    assert limiter._expires == {}


def test_rate_limiter_enforces_max_entries_ceiling(monkeypatch):
    import core.security as security_mod

    clock = [2000.0]
    monkeypatch.setattr(security_mod.time, "monotonic", lambda: clock[0])

    limiter = RateLimiter(sweep_interval=60.0, max_entries=5)
    for i in range(10):
        assert limiter.allow(f"login:10.0.0.{i}", limit=5, window_seconds=300)

    assert len(limiter._hits) == 5
    assert len(limiter._expires) == 5
    assert set(limiter._hits.keys()) == {f"login:10.0.0.{i}" for i in range(5, 10)}


def test_rate_limiter_thread_safe_under_concurrent_allow():
    import threading

    limiter = RateLimiter(sweep_interval=1.0, max_entries=200)
    workers = 8
    per_worker = 20
    limit = 50
    barrier = threading.Barrier(workers)
    allowed_counts = [0] * workers
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            count = 0
            for i in range(per_worker):
                if limiter.allow("shared:ip", limit=limit, window_seconds=60):
                    count += 1
                limiter.allow(f"unique:{idx}:{i}", limit=5, window_seconds=60)
            allowed_counts[idx] = count
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert sum(allowed_counts) == limit
    assert len(limiter._hits) <= 200
    assert set(limiter._hits.keys()) == set(limiter._expires.keys())


def test_csrf_token_roundtrip(app):
    with app.test_request_context("/"):
        token = generate_csrf()
        assert validate_csrf(token)
        assert not validate_csrf("tampered")
        assert not validate_csrf(None)


def test_user_store_authenticates_and_respects_active_flag(system):
    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    assert store.authenticate("root", "ChangeMe!123") == {"username": "root", "role": "admin"}
    assert store.authenticate("root", "wrong") is None

    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    assert store.authenticate("viewer1", "ViewerPass!123")["role"] == "viewer"
    assert system.db.set_user_active("viewer1", False)
    assert store.authenticate("viewer1", "ViewerPass!123") is None
    assert store.change_password("viewer1", "AnotherPass!123")
    system.db.set_user_active("viewer1", True)
    assert store.authenticate("viewer1", "AnotherPass!123") is not None


def test_user_store_authenticate_runs_constant_work_on_all_failure_paths(system, monkeypatch):
    import core.security as security_mod

    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    active_hash = hash_password("ActivePass!123")
    inactive_hash = hash_password("InactivePass!123")
    system.db.create_user("active_user", active_hash, "viewer")
    system.db.create_user("inactive_user", inactive_hash, "viewer")
    assert system.db.set_user_active("inactive_user", False) is True

    # Dummy hash must use the same algorithm and iteration count as hash_password.
    assert security_mod._DUMMY_PASSWORD_HASH.startswith("pbkdf2:sha256:600000$")

    calls: list[tuple[str, str]] = []
    real_verify = security_mod.verify_password

    def spy_verify(password_hash: str, password: str) -> bool:
        calls.append((password_hash, password))
        return real_verify(password_hash, password)

    monkeypatch.setattr(security_mod, "verify_password", spy_verify)

    # 1. Non-existent user
    assert store.authenticate("missing_user", "AnyPass!123") is None
    assert calls == [(security_mod._DUMMY_PASSWORD_HASH, "AnyPass!123")]

    # 2. Inactive user (even when supplying the real stored password)
    calls.clear()
    assert store.authenticate("inactive_user", "InactivePass!123") is None
    assert calls == [(security_mod._DUMMY_PASSWORD_HASH, "InactivePass!123")]

    # 3. Active user with wrong password
    calls.clear()
    assert store.authenticate("active_user", "WrongPass!123") is None
    assert calls == [(active_hash, "WrongPass!123")]

    # 4. Active user with valid password still succeeds
    calls.clear()
    assert store.authenticate("active_user", "ActivePass!123") == {
        "username": "active_user",
        "role": "viewer",
    }
    assert calls == [(active_hash, "ActivePass!123")]


def test_user_store_authenticate_rejects_missing_or_inactive_even_if_verify_succeeds(
    system, monkeypatch
):
    import core.security as security_mod

    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    system.db.create_user("inactive_user", hash_password("InactivePass!123"), "viewer")
    assert system.db.set_user_active("inactive_user", False) is True

    monkeypatch.setattr(security_mod, "verify_password", lambda _h, _p: True)

    assert store.authenticate("nonexistent", "anything") is None
    assert store.authenticate("inactive_user", "InactivePass!123") is None


def _make_proxy_app(config_file, monkeypatch, trust_proxy: str, hops: str | None = None):
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.setenv("TRAFFIC_TRUST_PROXY", trust_proxy)
    if hops is None:
        monkeypatch.delenv("TRAFFIC_TRUST_PROXY_HOPS", raising=False)
    else:
        monkeypatch.setenv("TRAFFIC_TRUST_PROXY_HOPS", hops)
    application = create_app(config_path=str(config_file), start_worker=False)
    application.config.update(TESTING=True)

    @application.route("/_test_ip")
    def _test_ip():
        return client_ip()

    return application


def test_client_ip_without_trusted_proxy_ignores_xff_and_validates_syntax(config_file, monkeypatch):
    application = _make_proxy_app(config_file, monkeypatch, trust_proxy="0")
    try:
        client = application.test_client()
        resp = client.get(
            "/_test_ip",
            headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.5"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert resp.get_data(as_text=True) == "127.0.0.1"

        bad = client.get("/_test_ip", environ_base={"REMOTE_ADDR": "not-an-ip"})
        assert bad.get_data(as_text=True) == "unknown"
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_stream_per_user_cap_and_slot_release(app):
    traffic = app.extensions["traffic"]
    traffic["system"].set_latest_jpeg(b"\xff\xd8\xff\xd9")
    traffic["system"].db.create_user("viewer_cap", hash_password("ViewerPass!123"), "viewer")

    client = app.test_client()
    login(client, "viewer_cap", "ViewerPass!123")

    open_streams = []
    try:
        for _ in range(2):
            resp = client.get("/stream", buffered=False)
            assert resp.status_code == 200
            chunk = next(resp.response)
            assert b"--frame" in chunk
            open_streams.append(resp)

        rejected = client.get("/stream")
        assert rejected.status_code == 429
        assert "Retry-After" in rejected.headers

        # Closing one stream must immediately release its slot.
        open_streams.pop().close()
        replacement = client.get("/stream", buffered=False)
        assert replacement.status_code == 200
        open_streams.append(replacement)
    finally:
        for resp in open_streams:
            resp.close()

    assert traffic["streams"]["active_total"] == 0
    assert traffic["streams"]["active_by_user"] == {}


def test_stream_global_cap_across_users(app):
    traffic = app.extensions["traffic"]
    traffic["system"].set_latest_jpeg(b"\xff\xd8\xff\xd9")
    for name in ("v1", "v2", "v3"):
        traffic["system"].db.create_user(name, hash_password("ViewerPass!123"), "viewer")

    clients = {}
    for name in ("v1", "v2", "v3"):
        c = app.test_client()
        login(c, name, "ViewerPass!123")
        clients[name] = c

    open_streams = []
    try:
        for name in ("v1", "v2"):
            for _ in range(2):
                resp = clients[name].get("/stream", buffered=False)
                assert resp.status_code == 200
                next(resp.response)
                open_streams.append(resp)

        # Global cap (4) is now full; a third user must receive 503 + Retry-After.
        rejected = clients["v3"].get("/stream")
        assert rejected.status_code == 503
        assert "Retry-After" in rejected.headers

        # Releasing one global slot allows v3 to connect.
        open_streams.pop().close()
        allowed = clients["v3"].get("/stream", buffered=False)
        assert allowed.status_code == 200
        open_streams.append(allowed)
    finally:
        for resp in open_streams:
            resp.close()

    assert traffic["streams"]["active_total"] == 0
    assert traffic["streams"]["active_by_user"] == {}


def test_stream_stops_after_max_duration_and_releases_slot(app):
    traffic = app.extensions["traffic"]
    traffic["config"]["processing"]["max_stream_seconds"] = 0.15
    traffic["system"].set_latest_jpeg(b"\xff\xd8\xff\xd9")

    client = app.test_client()
    login(client)

    started = time.monotonic()
    resp = client.get("/stream", buffered=True)
    elapsed = time.monotonic() - started
    assert resp.status_code == 200
    assert b"--frame" in resp.get_data()
    assert elapsed < 2.0
    assert traffic["streams"]["active_total"] == 0
    assert traffic["streams"]["active_by_user"] == {}


def test_stream_stops_after_idle_timeout_when_no_frames(app):
    traffic = app.extensions["traffic"]
    traffic["config"]["processing"]["stream_idle_seconds"] = 0.15
    traffic["system"].set_latest_jpeg(None)

    client = app.test_client()
    login(client)

    started = time.monotonic()
    resp = client.get("/stream", buffered=True)
    elapsed = time.monotonic() - started
    assert resp.status_code == 200
    assert resp.get_data() == b""
    assert elapsed < 2.0
    assert traffic["streams"]["active_total"] == 0
    assert traffic["streams"]["active_by_user"] == {}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _open_raw_stream(host: str, port: int, cookie_header: str) -> tuple[socket.socket, int]:
    sock = socket.create_connection((host, port), timeout=5.0)
    req = (
        f"GET /stream HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Cookie: {cookie_header}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    sock.sendall(req)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    status_line = buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    match = re.match(r"HTTP/\d\.\d\s+(\d+)", status_line)
    assert match, f"unexpected HTTP response: {status_line!r}"
    return sock, int(match.group(1))


def test_gunicorn_healthz_stays_responsive_under_eight_viewer_streams(tmp_path):
    cfg = base_config(tmp_path)
    cfg_path = tmp_path / "gunicorn_config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # Seed a viewer account in the SQLite DB before starting Gunicorn.
    db = Database(cfg["database"]["path"])
    db.create_user("viewer", hash_password("ViewerPass!123"), "viewer")

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "TRAFFIC_CONFIG": str(cfg_path),
            "TRAFFIC_ADMIN_USER": "admin",
            "TRAFFIC_ADMIN_PASSWORD": "ChangeMe!123",
            "TRAFFIC_SECRET_KEY": "test-secret-key",
            "TRAFFIC_DISABLE_WORKER": "0",
        }
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--bind",
            f"127.0.0.1:{port}",
            "--workers",
            "1",
            "--threads",
            "8",
            "--timeout",
            "30",
            "wsgi:app",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    sockets: list[socket.socket] = []
    try:
        # Wait for Gunicorn to start serving /healthz.
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.25)
        assert ready, f"gunicorn failed to start: {proc.stderr.read().decode(errors='replace') if proc.stderr else ''}"

        # Log in as viewer and capture session cookie.
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        login_html = opener.open(f"{base}/login", timeout=3.0).read().decode("utf-8")
        csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', login_html)
        assert csrf_match, "missing CSRF token on /login"
        form = urllib.parse.urlencode(
            {
                "username": "viewer",
                "password": "ViewerPass!123",
                "csrf_token": csrf_match.group(1),
            }
        ).encode("utf-8")
        opener.open(urllib.request.Request(f"{base}/login", data=form), timeout=3.0)
        cookie_header = "; ".join(f"{c.name}={c.value}" for c in jar)
        assert "session=" in cookie_header

        # Wait briefly for the live worker to encode at least one frame so /stream
        # flushes HTTP 200 headers immediately for accepted streams.
        for _ in range(40):
            try:
                with opener.open(f"{base}/snapshot.jpg", timeout=1.0) as snap:
                    if snap.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        statuses: list[int] = []
        for _ in range(8):
            sock, status = _open_raw_stream("127.0.0.1", port, cookie_header)
            sockets.append(sock)
            statuses.append(status)

        assert statuses.count(200) == 2, f"expected 2 allowed streams for single viewer, got {statuses}"
        assert all(s in (429, 503) for s in statuses[2:]), f"expected excess streams rejected, got {statuses}"

        # /healthz must stay responsive while streams are held open.
        with urllib.request.urlopen(f"{base}/healthz", timeout=3.0) as resp:
            assert resp.status == 200
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize(
    "target",
    [
        None,
        "",
        " ",
        "upload",
        "//",
        "//example.com",
        "///example.com",
        "/\t/example.com",
        "/\r/example.com",
        "/\n/example.com",
        "/\x00/example.com",
        "/\x7f/example.com",
        "/\\example.com",
        "\\/example.com",
        "https://example.com",
        "http://example.com/path",
        "javascript:alert(1)",
        " /upload",
        "/upload ",
    ],
)
def test_safe_next_rejects_unsafe_targets(target):
    assert _safe_next(target) is None


@pytest.mark.parametrize(
    "target",
    [
        "/",
        "/upload",
        "/?tab=1",
        "/upload?filter=recent",
        "/upload?filter=recent#top",
    ],
)
def test_safe_next_accepts_relative_paths(target):
    assert _safe_next(target) == target


def _extract_login_form(html: str) -> tuple[str, str]:
    action_match = re.search(r'<form[^>]+action="([^"]+)"', html)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert action_match, "login form is missing an action attribute"
    assert csrf_match, "login form is missing a CSRF token"
    return action_match.group(1), csrf_match.group(1)


@pytest.mark.parametrize(
    "raw_next",
    [
        "/%09/example.com",
        "/\\example.com",
        "//example.com",
        "/%0d/example.com",
        "https://example.com",
    ],
)
def test_login_rejects_open_redirect_targets(client, raw_next):
    get_resp = client.get(f"/login?next={raw_next}")
    assert get_resp.status_code == 200
    form_action, csrf_token = _extract_login_form(get_resp.get_data(as_text=True))
    assert form_action == "/login"

    post_resp = client.post(
        f"/login?next={raw_next}",
        data={
            "username": "admin",
            "password": "ChangeMe!123",
            "csrf_token": csrf_token,
        },
    )
    assert post_resp.status_code == 302
    location = post_resp.headers["Location"]
    parsed = urlsplit(location)
    assert parsed.scheme == ""
    assert parsed.netloc == ""
    assert location == "/"


@pytest.mark.parametrize(
    "valid_next",
    [
        "/upload",
        "/?tab=1",
        "/upload?filter=recent",
    ],
)
def test_login_preserves_valid_relative_next(client, valid_next):
    get_resp = client.get("/login", query_string={"next": valid_next})
    assert get_resp.status_code == 200
    form_action, csrf_token = _extract_login_form(get_resp.get_data(as_text=True))
    assert form_action.startswith("/login?next=")

    post_resp = client.post(
        form_action,
        data={
            "username": "admin",
            "password": "ChangeMe!123",
            "csrf_token": csrf_token,
        },
    )
    assert post_resp.status_code == 302
    assert post_resp.headers["Location"] == valid_next


def test_camera_source_credentials_redacted_in_endpoints_and_logs(config_file, monkeypatch, caplog):
    import logging

    import cv2

    from dashboard.app import create_app

    secret = "INERT_RTSP_SECRET_9f2a1c"
    raw_rtsp = f"rtsp://camuser:{secret}@127.0.0.1:554/live"

    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", raw_rtsp)
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    application = create_app(config_path=str(config_file), start_worker=False)
    application.config.update(TESTING=True)
    try:
        system = application.extensions["traffic"]["system"]
        worker = application.extensions["traffic"]["worker"]

        # Create a viewer user and authenticate
        system.db.create_user("viewer_rtsp", hash_password("ViewerPass!123"), "viewer")
        viewer = application.test_client()
        login(viewer, "viewer_rtsp", "ViewerPass!123")

        status_resp = viewer.get("/api/status")
        assert status_resp.status_code == 200
        status_json = status_resp.get_json()

        stats_resp = viewer.get("/api/stats")
        assert stats_resp.status_code == 200
        stats_json = stats_resp.get_json()

        index_resp = viewer.get("/")
        assert index_resp.status_code == 200
        index_html = index_resp.get_data(as_text=True)

        api_client = application.test_client()
        api_status_resp = api_client.get("/api/status", headers={"X-API-Key": "test-api-key"})
        assert api_status_resp.status_code == 200
        api_status_json = api_status_resp.get_json()

        assert secret not in status_json["worker"]["source"]
        assert secret not in stats_json["worker"]["source"]
        assert secret not in index_html
        assert secret not in api_status_json["worker"]["source"]
        assert status_json["worker"]["source"] == "rtsp://camuser:***@127.0.0.1:554/live"

        # Verify worker._open() passes raw URL to cv2.VideoCapture, while errors and logs stay redacted
        seen_sources: list[str] = []

        class _ClosedCap:
            def isOpened(self):
                return False

            def release(self):
                pass

        def _fake_capture_closed(src):
            seen_sources.append(src)
            return _ClosedCap()

        monkeypatch.setattr(cv2, "VideoCapture", _fake_capture_closed)
        with caplog.at_level(logging.INFO, logger="traffic.worker"):
            assert worker._open() is None

        assert seen_sources == [raw_rtsp]
        assert secret not in worker.last_error
        assert "rtsp://camuser:***@127.0.0.1:554/live" in worker.last_error
        assert secret not in caplog.text

        # Verify worker._open() success log also redacts the credential
        caplog.clear()

        class _OpenCap:
            def isOpened(self):
                return True

            def set(self, *_args):
                return True

            def release(self):
                pass

        monkeypatch.setattr(cv2, "VideoCapture", lambda src: _OpenCap())
        with caplog.at_level(logging.INFO, logger="traffic.worker"):
            cap = worker._open()
            assert cap is not None
            cap.release()
        assert secret not in caplog.text
        assert "rtsp://camuser:***@127.0.0.1:554/live" in caplog.text

        # Verify CLI run_system() open failure log redacts the credential
        caplog.clear()
        seen_sources.clear()
        monkeypatch.setattr(cv2, "VideoCapture", _fake_capture_closed)
        with caplog.at_level(logging.ERROR, logger="traffic.main"):
            system.run_system(video_source=raw_rtsp)
        assert seen_sources == [raw_rtsp]
        assert secret not in caplog.text
        assert "rtsp://camuser:***@127.0.0.1:554/live" in caplog.text
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_client_ip_with_trusted_proxy_extracts_rightmost_hop_and_validates(config_file, monkeypatch):
    application = _make_proxy_app(config_file, monkeypatch, trust_proxy="1")
    try:
        client = application.test_client()
        # Spoofed leftmost entry must be ignored in favor of the rightmost trusted hop.
        spoofed = client.get(
            "/_test_ip",
            headers={"X-Forwarded-For": "198.51.100.7, 127.0.0.1"},
            environ_base={"REMOTE_ADDR": "10.0.0.1"},
        )
        assert spoofed.get_data(as_text=True) == "127.0.0.1"

        # Single-proxy overwrite (nginx X-Forwarded-For: $remote_addr) works with default 1 hop.
        single = client.get(
            "/_test_ip",
            headers={"X-Forwarded-For": "203.0.113.42"},
            environ_base={"REMOTE_ADDR": "10.0.0.1"},
        )
        assert single.get_data(as_text=True) == "203.0.113.42"

        # Invalid IP syntax falls back safely to "unknown".
        invalid = client.get(
            "/_test_ip",
            headers={"X-Forwarded-For": "198.51.100.7, invalid-ip"},
            environ_base={"REMOTE_ADDR": "10.0.0.1"},
        )
        assert invalid.get_data(as_text=True) == "unknown"
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_trusted_proxy_hops_multi_hop_and_invalid_values(config_file, monkeypatch):
    multi = _make_proxy_app(config_file, monkeypatch, trust_proxy="1", hops="2")
    try:
        resp = multi.test_client().get(
            "/_test_ip",
            headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.9, 10.0.0.1"},
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
        )
        assert resp.get_data(as_text=True) == "203.0.113.9"
    finally:
        multi.extensions["traffic"]["worker"].stop()

    for bad_hops in ("0", "-1", "not-a-number"):
        disabled = _make_proxy_app(config_file, monkeypatch, trust_proxy="1", hops=bad_hops)
        try:
            resp = disabled.test_client().get(
                "/_test_ip",
                headers={"X-Forwarded-For": "203.0.113.9"},
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            assert resp.get_data(as_text=True) == "127.0.0.1"
        finally:
            disabled.extensions["traffic"]["worker"].stop()


def test_login_spoofed_xff_hits_rate_limit_and_audits_real_ip(config_file, monkeypatch):
    application = _make_proxy_app(config_file, monkeypatch, trust_proxy="1")
    try:
        client = application.test_client()
        html = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

        statuses = []
        for i in range(1, 11):
            resp = client.post(
                "/login",
                data={"csrf_token": token, "username": "admin", "password": "WrongPassword!999"},
                headers={"X-Forwarded-For": f"198.51.100.{i}, 127.0.0.1"},
                environ_base={"REMOTE_ADDR": "10.0.0.1"},
            )
            statuses.append(resp.status_code)

        assert statuses[:5] == [401] * 5
        assert statuses[5:] == [429] * 5

        audit_rows = application.extensions["traffic"]["system"].db.recent_audit(20)
        failed = [row for row in audit_rows if row["action"] == "login_failed"]
        assert len(failed) == 5
        assert all(row["ip"] == "127.0.0.1" for row in failed)
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_login_invalid_csrf_does_not_insert_rate_limiter_keys(config_file, monkeypatch):
    application = _make_proxy_app(config_file, monkeypatch, trust_proxy="1")
    try:
        client = application.test_client()
        limiter = application.extensions["traffic"]["limiter"]
        for i in range(1, 11):
            resp = client.post(
                "/login",
                data={"username": "admin", "password": "WrongPassword!999"},
                headers={"X-Forwarded-For": f"198.51.100.{i}, 127.0.0.1"},
                environ_base={"REMOTE_ADDR": "10.0.0.1"},
            )
            assert resp.status_code == 403
        assert len(limiter._hits) == 0
    finally:
        application.extensions["traffic"]["worker"].stop()


def test_rate_limiter_evicts_expired_keys_and_enforces_cap(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])

    limiter = RateLimiter(max_keys=3, sweep_interval=10.0)
    assert limiter.allow("k1", limit=2, window_seconds=5)
    assert limiter.allow("k2", limit=2, window_seconds=5)
    assert set(limiter._hits.keys()) == {"k1", "k2"}

    # Advance past both window_seconds and sweep_interval; periodic sweep evicts expired keys.
    now[0] += 11.0
    assert limiter.allow("k3", limit=2, window_seconds=5)
    assert set(limiter._hits.keys()) == {"k3"}

    # Enforce hard key cap by evicting least-recently active keys when full.
    for idx in range(10):
        now[0] += 0.1
        assert limiter.allow(f"active-{idx}", limit=5, window_seconds=60)
        assert len(limiter._hits) <= 3
    assert set(limiter._hits.keys()) == {"active-7", "active-8", "active-9"}

    # Invalid max_keys is rejected.
    with pytest.raises(ValueError):
        RateLimiter(max_keys=0)


def test_rate_limiter_is_allowed_record_and_prunes_expired(monkeypatch):
    now = 100.0
    monkeypatch.setattr(security.time, "monotonic", lambda: now)

    limiter = RateLimiter(max_keys=10, sweep_interval=60.0)
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert "k" not in limiter._hits

    assert limiter.record("k", window_seconds=10) == 1
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert limiter.record("k", window_seconds=10) == 2
    assert not limiter.is_allowed("k", limit=2, window_seconds=10)

    now = 111.0
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert "k" not in limiter._hits


def _csrf_token(client) -> str:
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "login form is missing a CSRF token"
    return match.group(1)


def test_login_rate_limit_not_bypassed_by_other_account_login(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer1", hash_password("ViewerTestPassword!2026"), "viewer"
    )
    client = app.test_client()
    max_attempts = int(app.extensions["traffic"]["config"]["security"]["max_login_attempts"])

    csrf = _csrf_token(client)
    for i in range(max_attempts - 1):
        resp = client.post(
            "/login",
            data={"username": "admin", "password": f"wrong-pass-batch1-{i}", "csrf_token": csrf},
        )
        assert resp.status_code == 401

    # Valid login on a different account from the same IP must succeed without resetting admin's counter.
    ok = client.post(
        "/login",
        data={"username": "viewer1", "password": "ViewerTestPassword!2026", "csrf_token": csrf},
    )
    assert ok.status_code == 302

    # Subsequent failed admin attempts from the same IP must hit HTTP 429 once max_attempts is reached.
    csrf = _csrf_token(client)
    codes = [
        client.post(
            "/login",
            data={"username": "admin", "password": f"wrong-pass-batch2-{i}", "csrf_token": csrf},
        ).status_code
        for i in range(max_attempts - 1)
    ]
    assert codes[0] == 401
    assert 429 in codes
    assert all(code == 429 for code in codes[1:])


def test_login_rate_limit_normalizes_username_and_isolates_nat_users(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer1", hash_password("ViewerTestPassword!2026"), "viewer"
    )
    client = app.test_client()
    max_attempts = int(app.extensions["traffic"]["config"]["security"]["max_login_attempts"])

    csrf = _csrf_token(client)
    variants = ["admin", "Admin", "ADMIN", " admin ", "AdMiN"]
    for i in range(max_attempts):
        resp = client.post(
            "/login",
            data={"username": variants[i % len(variants)], "password": f"wrong-{i}", "csrf_token": csrf},
        )
        assert resp.status_code == 401

    # Case variation of the locked-out username must still be rate-limited.
    blocked = client.post(
        "/login",
        data={"username": "ADMIN", "password": "ChangeMe!123", "csrf_token": csrf},
    )
    assert blocked.status_code == 429

    # Another legitimate user behind the same NAT IP is not locked out by admin's failures.
    viewer_resp = client.post(
        "/login",
        data={"username": "viewer1", "password": "ViewerTestPassword!2026", "csrf_token": csrf},
    )
    assert viewer_resp.status_code == 302


def test_login_rate_limit_enforces_ip_cap_across_accounts(app):
    client = app.test_client()
    security_cfg = app.extensions["traffic"]["config"]["security"]
    max_attempts = int(security_cfg["max_login_attempts"])
    ip_max_attempts = int(security_cfg.get("max_ip_login_attempts", max_attempts * 3))

    csrf = _csrf_token(client)
    for i in range(ip_max_attempts):
        resp = client.post(
            "/login",
            data={"username": f"user_{i}", "password": "wrong-password", "csrf_token": csrf},
        )
        assert resp.status_code == 401

    # Further attempts from the same IP for a brand-new username must hit the IP-level 429 cap.
    blocked = client.post(
        "/login",
        data={"username": "brand_new_user", "password": "wrong-password", "csrf_token": csrf},
    )
    assert blocked.status_code == 429


def test_rate_limiter_thread_safety():
    limiter = RateLimiter(max_keys=100, sweep_interval=60.0)
    results: list[bool] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        local = [limiter.allow("shared", limit=20, window_seconds=60) for _ in range(10)]
        with results_lock:
            results.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 80
    assert sum(results) == 20


def test_current_user_rejects_revoked_expired_deactivated_and_reflects_role_updates(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op_role", hash_password("OperatorPass!123"), "viewer")

    # Active session returns live user and reflects DB role updates immediately
    sid = db.create_session("op_role", ttl=3600)
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() == {"username": "op_role", "role": "viewer"}

    with db._connect() as conn:
        conn.execute("UPDATE users SET role=? WHERE username=?", ("operator", "op_role"))
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() == {"username": "op_role", "role": "operator"}

    # Revoked session is rejected and clears stale cookie state
    db.revoke_session(sid)
    with app.test_request_context("/"):
        session["sid"] = sid
        assert current_user() is None
        assert "sid" not in session

    # Expired session is rejected and clears stale cookie state
    expired_sid = db.create_session("op_role", ttl=-5)
    with app.test_request_context("/"):
        session["sid"] = expired_sid
        assert current_user() is None
        assert "sid" not in session

    # Deactivated user session is rejected
    active_sid = db.create_session("op_role", ttl=3600)
    db.set_user_active("op_role", False)
    with app.test_request_context("/"):
        session["sid"] = active_sid
        assert current_user() is None
        assert "sid" not in session

    # Legacy cookie without sid is rejected and cleared
    with app.test_request_context("/"):
        session["username"] = "op_role"
        session["role"] = "admin"
        assert current_user() is None
        assert "username" not in session
        assert "role" not in session


def test_session_cookie_stores_only_sid_and_csrf(app):
    client = app.test_client()
    login(client, "admin", "ChangeMe!123")
    with client.session_transaction() as sess:
        assert "sid" in sess
        assert "username" not in sess
        assert "role" not in sess


def test_role_change_takes_effect_immediately_on_next_request(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("promoted", hash_password("PromotedPass!123"), "viewer")
    client = app.test_client()
    login(client, "promoted", "PromotedPass!123")
    token = page_csrf(client)

    # Viewer cannot override
    resp = client.post("/api/override", json={"lane": "north", "duration": 10}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 403

    # Promote to operator in SQLite -> takes effect on next request without re-login
    with db._connect() as conn:
        conn.execute("UPDATE users SET role=? WHERE username=?", ("operator", "promoted"))
    resp = client.post("/api/override", json={"lane": "north", "duration": 10}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 200


def test_logout_revokes_only_current_session_and_blocks_cookie_replay(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op_logout", hash_password("OperatorPass!123"), "operator")

    client_a = app.test_client()
    client_b = app.test_client()
    login(client_a, "op_logout", "OperatorPass!123")
    login(client_b, "op_logout", "OperatorPass!123")

    token_b = page_csrf(client_b)
    captured_cookie_b = client_b.get_cookie("session")
    assert captured_cookie_b is not None

    # Logout Session B
    logout_resp = client_b.post("/logout", data={"csrf_token": token_b})
    assert logout_resp.status_code == 302
    assert "/login" in logout_resp.headers["Location"]

    # Session A remains valid
    assert client_a.get("/api/stats").status_code == 200

    # Replaying Session B's captured cookie fails with 401 on API and 302 on HTML
    replay_client = app.test_client()
    replay_client.set_cookie("session", captured_cookie_b.value)
    assert replay_client.get("/api/stats").status_code == 401
    replay_client.set_cookie("session", captured_cookie_b.value)
    html_resp = replay_client.get("/")
    assert html_resp.status_code == 302
    assert "/login" in html_resp.headers["Location"]


def test_acceptance_password_change_logout_and_deactivation_revoke_sessions(app):
    db_path = app.extensions["traffic"]["system"].db.path
    db = Database(db_path)
    db.create_user("op_test", hash_password("InitialPass!123"), "operator")

    # 1. Log in as op_test in Session A and Session B
    client_a = app.test_client()
    client_b = app.test_client()
    login(client_a, "op_test", "InitialPass!123")
    login(client_b, "op_test", "InitialPass!123")

    csrf_a = page_csrf(client_a)
    csrf_b = page_csrf(client_b)
    assert client_a.get("/api/stats").status_code == 200
    assert client_b.get("/api/stats").status_code == 200

    # 2. Call POST /account/password from Session B
    pw_resp = client_b.post(
        "/account/password",
        data={
            "current_password": "InitialPass!123",
            "new_password": "RotatedPass!456",
            "confirm_password": "RotatedPass!456",
            "csrf_token": csrf_b,
        },
    )
    assert pw_resp.status_code == 302
    assert "password=changed" in pw_resp.headers["Location"]

    # Session B gets a fresh session and stays authenticated
    assert client_b.get("/api/stats").status_code == 200

    # Session A's stale cookie is rejected with 401 on GET /api/stats and POST /api/override
    cookie_a = client_a.get_cookie("session")
    assert cookie_a is not None
    assert client_a.get("/api/stats").status_code == 401
    # Re-attach stale cookie A to test POST /api/override explicitly
    client_a.set_cookie("session", cookie_a.value)
    override_a = client_a.post(
        "/api/override",
        json={"lane": "north", "duration": 10},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert override_a.status_code == 401

    # 3. Capture Session B's cookie, call POST /logout on Session B, replay captured cookie
    csrf_b_new = page_csrf(client_b)
    cookie_b = client_b.get_cookie("session")
    assert cookie_b is not None
    logout_b = client_b.post("/logout", data={"csrf_token": csrf_b_new})
    assert logout_b.status_code == 302

    replay_b = app.test_client()
    replay_b.set_cookie("session", cookie_b.value)
    assert replay_b.get("/api/stats").status_code == 401

    # 4. Log in fresh, deactivate op_test via Database(db_path).set_user_active("op_test", False)
    client_c = app.test_client()
    login(client_c, "op_test", "RotatedPass!456")
    csrf_c = page_csrf(client_c)
    cookie_c = client_c.get_cookie("session")
    assert cookie_c is not None
    assert client_c.get("/api/stats").status_code == 200

    assert Database(db_path).set_user_active("op_test", False) is True
    assert client_c.get("/api/stats").status_code == 401
    client_c.set_cookie("session", cookie_c.value)
    override_c = client_c.post(
        "/api/override",
        json={"lane": "north", "duration": 10},
        headers={"X-CSRF-Token": csrf_c},
    )
    assert override_c.status_code == 401

    # 5. X-API-Key authentication continues working without a session cookie
    anon = app.test_client()
    assert anon.get("/api/stats", headers={"X-API-Key": "test-api-key"}).status_code == 200
