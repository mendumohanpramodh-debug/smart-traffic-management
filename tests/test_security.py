from __future__ import annotations

import re
import threading

import pytest

from core import security
from core.security import (
    RateLimiter,
    UserStore,
    client_ip,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from dashboard.app import create_app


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

