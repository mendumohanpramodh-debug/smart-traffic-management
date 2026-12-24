from __future__ import annotations

import re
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
from dashboard.app import _safe_next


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

