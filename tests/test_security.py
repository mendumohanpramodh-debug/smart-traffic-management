from __future__ import annotations

import re
import threading

import core.security as security_mod
from core.security import (
    RateLimiter,
    UserStore,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)


def _csrf_token(client) -> str:
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "login form is missing a CSRF token"
    return match.group(1)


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


def test_rate_limiter_is_allowed_record_and_prunes_expired(monkeypatch):
    now = 100.0
    monkeypatch.setattr(security_mod.time, "monotonic", lambda: now)

    limiter = RateLimiter()
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert "k" not in limiter._hits

    assert limiter.record("k", window_seconds=10) == 1
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert limiter.record("k", window_seconds=10) == 2
    assert not limiter.is_allowed("k", limit=2, window_seconds=10)

    now = 111.0
    assert limiter.is_allowed("k", limit=2, window_seconds=10)
    assert "k" not in limiter._hits


def test_rate_limiter_thread_safety():
    limiter = RateLimiter()
    limit = 20
    threads = 10
    per_thread = 10
    allowed_count = 0
    count_lock = threading.Lock()
    barrier = threading.Barrier(threads)

    def worker():
        nonlocal allowed_count
        local_allowed = 0
        barrier.wait()
        for _ in range(per_thread):
            if limiter.allow("shared", limit=limit, window_seconds=60):
                local_allowed += 1
        with count_lock:
            allowed_count += local_allowed

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()

    assert allowed_count == limit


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

