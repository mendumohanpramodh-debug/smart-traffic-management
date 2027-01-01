from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from core.security import (
    RateLimiter,
    UserStore,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from dashboard.routes.auth import _safe_next
from tests.test_security import _extract_login_form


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
