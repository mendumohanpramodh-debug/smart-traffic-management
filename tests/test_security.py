from __future__ import annotations

import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from core.security import (
    RateLimiter,
    UserStore,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from tests.conftest import ROOT, base_config, login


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
    traffic["system"]._latest_jpeg = None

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
    from core.db import Database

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
