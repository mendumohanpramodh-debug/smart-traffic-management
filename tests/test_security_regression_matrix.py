"""Standalone security regression matrix for the Smart Traffic dashboard.

Fast, weight-free test suite exercising Flask ``test_client()`` against a
temporary SQLite database with zero YOLO model downloads and no PyYAML
dependency.

Matrices covered:
1. Auth boundaries (unauthenticated, bogus X-API-Key, RBAC, CSRF)
2. Security headers & Content-Security-Policy (CSP) invariants
3. Open-redirect prevention on ``/login?next=...``
4. Path-traversal protection on output, upload, and snapshot routes
5. XSS / template-injection payload handling
6. Session cookie hardening & server-side logout invalidation
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest

from core.security import hash_password
from dashboard.app import _safe_next, create_app
from tests.conftest import base_config

ADMIN_USER = "admin"
ADMIN_PASS = "ChangeMe!123"
OPERATOR_USER = "matrix_operator"
OPERATOR_PASS = "OperatorPass!123"
VIEWER_USER = "matrix_viewer"
VIEWER_PASS = "ViewerPass!123"
VALID_API_KEY = "test-api-key"


# ---------------------------------------------------------------------------
# Helpers & fast module-scoped fixtures
# ---------------------------------------------------------------------------


def _build_app(tmp_path: Path, monkeypatch_or_none=None):
    cfg = base_config(tmp_path)
    cfg["security"]["api_key"] = VALID_API_KEY
    cfg["security"]["secret_key"] = "matrix-test-secret-key"
    cfg_path = tmp_path / "matrix_config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    if monkeypatch_or_none is not None:
        monkeypatch_or_none.setenv("TRAFFIC_ADMIN_USER", ADMIN_USER)
        monkeypatch_or_none.setenv("TRAFFIC_ADMIN_PASSWORD", ADMIN_PASS)
        monkeypatch_or_none.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    application = create_app(config_path=str(cfg_path), start_worker=False)
    return application


@pytest.fixture(scope="module")
def sec_app(tmp_path_factory):
    """Module-scoped Flask app backed by a temporary SQLite database."""
    import os

    tmp_path = tmp_path_factory.mktemp("security_matrix")
    prev_env = {
        key: os.environ.get(key)
        for key in ("TRAFFIC_ADMIN_USER", "TRAFFIC_ADMIN_PASSWORD", "TRAFFIC_DISABLE_WORKER", "TRAFFIC_COOKIE_SECURE")
    }
    os.environ["TRAFFIC_ADMIN_USER"] = ADMIN_USER
    os.environ["TRAFFIC_ADMIN_PASSWORD"] = ADMIN_PASS
    os.environ.pop("TRAFFIC_DISABLE_WORKER", None)
    os.environ.pop("TRAFFIC_COOKIE_SECURE", None)

    try:
        application = _build_app(tmp_path)
        db = application.extensions["traffic"]["system"].db
        db.create_user(OPERATOR_USER, hash_password(OPERATOR_PASS), "operator")
        db.create_user(VIEWER_USER, hash_password(VIEWER_PASS), "viewer")

        # Seed benign directories/files so path-traversal checks have real directories.
        uploads_dir = Path(application.extensions["traffic"]["config"]["uploads"]["dir"])
        uploads_dir.mkdir(parents=True, exist_ok=True)
        output_dir = Path(application.extensions["traffic"]["config"]["uploads"]["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "legit_sample.mp4").write_bytes(b"sample-video-bytes")

        yield application
    finally:
        application.extensions["traffic"]["worker"].stop()
        for key, value in prev_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(autouse=True)
def _reset_rate_limiter(sec_app):
    """Keep parametrized login/upload tests isolated from in-process rate limits."""
    sec_app.extensions["traffic"]["limiter"]._hits.clear()


@pytest.fixture
def anon_client(sec_app):
    return sec_app.test_client()


def _login_csrf(client) -> str:
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "login form missing csrf_token"
    return match.group(1)


def _login_as(app, username: str, password: str):
    client = app.test_client()
    token = _login_csrf(client)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
    )
    assert resp.status_code == 302, resp.get_data(as_text=True)
    return client


def _page_csrf(client) -> str:
    html = client.get("/").get_data(as_text=True)
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "dashboard page missing csrf-token meta tag"
    return match.group(1)


@pytest.fixture(scope="module")
def admin_session(sec_app):
    client = _login_as(sec_app, ADMIN_USER, ADMIN_PASS)
    return client, _page_csrf(client)


@pytest.fixture(scope="module")
def operator_session(sec_app):
    client = _login_as(sec_app, OPERATOR_USER, OPERATOR_PASS)
    return client, _page_csrf(client)


@pytest.fixture(scope="module")
def viewer_session(sec_app):
    client = _login_as(sec_app, VIEWER_USER, VIEWER_PASS)
    return client, _page_csrf(client)


def _parse_csp(header: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_part in header.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        directives[tokens[0].lower()] = tokens[1:]
    return directives


# ---------------------------------------------------------------------------
# 1. Auth boundaries matrix
# ---------------------------------------------------------------------------

PROTECTED_API_ENDPOINTS = [
    # Sensitive read endpoints (@api_auth and @login_required)
    ("GET", "/metrics", None),
    ("GET", "/api/status", None),
    ("GET", "/api/stats", None),
    ("GET", "/api/violations", None),
    ("GET", "/api/signals", None),
    ("GET", "/api/audit", None),
    ("GET", "/api/users", None),
    ("GET", "/api/jobs/nonexistent-job-id", None),
    # Mutation endpoints (@login_required + @require_csrf)
    ("POST", "/api/users", {"username": "unauth_user", "password": "LongPassword!123", "role": "viewer"}),
    ("POST", "/api/override", {"lane": "north", "duration": 15}),
    ("POST", "/api/override/clear", {}),
    ("POST", "/api/purge", {"days": 90}),
]

BOGUS_API_KEYS = [
    "bogus-key",
    "test-api-key-extra",
    "test-api-ke",
    " ",
    "Bearer test-api-key",
]


@pytest.mark.parametrize("method,path,payload", PROTECTED_API_ENDPOINTS)
def test_protected_api_rejects_unauthenticated(anon_client, method, path, payload):
    kwargs = {"json": payload} if payload is not None else {}
    resp = anon_client.open(path, method=method, **kwargs)
    assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"
    assert resp.is_json
    assert resp.get_json().get("error") == "authentication required"


@pytest.mark.parametrize("method,path,payload", PROTECTED_API_ENDPOINTS)
@pytest.mark.parametrize("bogus_key", BOGUS_API_KEYS)
def test_protected_api_rejects_bogus_api_key(anon_client, method, path, payload, bogus_key):
    kwargs = {"headers": {"X-API-Key": bogus_key}}
    if payload is not None:
        kwargs["json"] = payload
    resp = anon_client.open(path, method=method, **kwargs)
    assert resp.status_code == 401, f"{method} {path} accepted bogus key {bogus_key!r}"
    assert resp.is_json


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("GET", "/api/audit", None),
        ("GET", "/api/users", None),
        ("GET", "/api/jobs/nonexistent-job-id", None),
        ("POST", "/api/users", {"username": "apikey_user", "password": "LongPassword!123", "role": "viewer"}),
        ("POST", "/api/override", {"lane": "north", "duration": 15}),
        ("POST", "/api/override/clear", {}),
        ("POST", "/api/purge", {"days": 90}),
    ],
)
def test_session_only_api_endpoints_reject_even_valid_api_key(anon_client, method, path, payload):
    """Admin/operator session-only endpoints must not be reachable with X-API-Key alone."""
    kwargs = {"headers": {"X-API-Key": VALID_API_KEY}}
    if payload is not None:
        kwargs["json"] = payload
    resp = anon_client.open(path, method=method, **kwargs)
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/"),
        ("GET", "/stream"),
        ("GET", "/snapshot.jpg"),
        ("GET", "/upload"),
        ("POST", "/upload"),
        ("GET", "/output/legit_sample.mp4"),
        ("POST", "/logout"),
        ("POST", "/account/password"),
    ],
)
def test_protected_non_api_routes_challenge_unauthenticated(anon_client, method, path):
    browser_resp = anon_client.open(path, method=method)
    assert browser_resp.status_code == 302
    assert "/login" in browser_resp.headers["Location"]

    json_resp = anon_client.open(path, method=method, headers={"Accept": "application/json"})
    assert json_resp.status_code == 401
    assert json_resp.is_json


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("POST", "/api/override", {"lane": "north", "duration": 10}),
        ("POST", "/api/override/clear", {}),
        ("GET", "/api/jobs/nonexistent-job-id", None),
        ("GET", "/api/audit", None),
        ("GET", "/api/users", None),
        ("POST", "/api/users", {"username": "v_try", "password": "LongPassword!123", "role": "viewer"}),
        ("POST", "/api/purge", {"days": 90}),
    ],
)
def test_rbac_viewer_cannot_access_operator_or_admin_endpoints(viewer_session, method, path, payload):
    client, csrf = viewer_session
    kwargs = {"headers": {"X-CSRF-Token": csrf}}
    if payload is not None:
        kwargs["json"] = payload
    resp = client.open(path, method=method, **kwargs)
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("GET", "/api/audit", None),
        ("GET", "/api/users", None),
        ("POST", "/api/users", {"username": "op_try", "password": "LongPassword!123", "role": "viewer"}),
        ("POST", "/api/purge", {"days": 90}),
    ],
)
def test_rbac_operator_cannot_access_admin_endpoints(operator_session, method, path, payload):
    client, csrf = operator_session
    kwargs = {"headers": {"X-CSRF-Token": csrf}}
    if payload is not None:
        kwargs["json"] = payload
    resp = client.open(path, method=method, **kwargs)
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/api/users", {"username": "nocsrf", "password": "LongPassword!123", "role": "viewer"}),
        ("/api/override", {"lane": "north", "duration": 10}),
        ("/api/override/clear", {}),
        ("/api/purge", {"days": 90}),
    ],
)
def test_api_mutations_reject_missing_or_invalid_csrf(admin_session, path, payload):
    client, _csrf = admin_session
    missing = client.post(path, json=payload)
    assert missing.status_code == 403

    bogus = client.post(path, json=payload, headers={"X-CSRF-Token": "invalid-csrf-token"})
    assert bogus.status_code == 403


# ---------------------------------------------------------------------------
# 2. Security headers & CSP matrix
# ---------------------------------------------------------------------------

EXTERNAL_ORIGIN_MARKERS = (
    "http://",
    "https://",
    "//",
    "cdn.",
    "cdnjs",
    "jsdelivr",
    "unpkg",
    "googleapis",
    "gstatic",
    "cloudflare",
)


@pytest.mark.parametrize(
    "path,authenticated",
    [
        ("/login", False),
        ("/healthz", False),
        ("/api/status", False),
        ("/api/stats", False),
        ("/", True),
        ("/upload", True),
        ("/api/status", True),
        ("/api/stats", True),
        ("/api/violations", True),
        ("/api/signals", True),
        ("/api/audit", True),
        ("/api/users", True),
        ("/metrics", True),
    ],
)
def test_security_headers_and_csp_invariants(anon_client, admin_session, path, authenticated):
    client = admin_session[0] if authenticated else anon_client
    resp = client.get(path)

    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "no-referrer"

    csp = resp.headers.get("Content-Security-Policy", "")
    assert csp, f"Missing Content-Security-Policy on {path}"
    directives = _parse_csp(csp)

    # script-src must be strict: 'self' only, no unsafe-inline / unsafe-eval, no external CDNs.
    assert "script-src" in directives
    script_src = directives["script-src"]
    assert "'self'" in script_src
    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src

    # No directive anywhere in CSP may reference external CDN or remote HTTP(S) origins.
    lower_csp = csp.lower()
    for marker in EXTERNAL_ORIGIN_MARKERS:
        assert marker not in lower_csp, f"Unexpected external origin marker {marker!r} in CSP: {csp}"

    assert directives.get("default-src") == ["'self'"]
    assert directives.get("frame-ancestors") == ["'none'"]
    assert directives.get("base-uri") == ["'self'"]
    assert directives.get("form-action") == ["'self'"]


@pytest.mark.parametrize(
    "path,authenticated",
    [
        ("/", True),
        ("/api/status", False),
        ("/api/status", True),
        ("/api/stats", False),
        ("/api/stats", True),
        ("/api/violations", True),
        ("/api/signals", True),
        ("/api/audit", True),
        ("/api/users", True),
    ],
)
def test_cache_control_no_store_on_auth_and_api_responses(anon_client, admin_session, path, authenticated):
    client = admin_session[0] if authenticated else anon_client
    resp = client.get(path)
    assert resp.headers.get("Cache-Control") == "no-store"


# ---------------------------------------------------------------------------
# 3. Open-redirect prevention matrix
# ---------------------------------------------------------------------------

OPEN_REDIRECT_PAYLOADS = [
    "https://evil.example",
    "http://evil.example/phish",
    "//evil.example",
    "///evil.example",
    "/\\evil.example",
    "\\/evil.example",
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "/\t/evil.example",
    "/\r\n/evil.example",
    "https://evil.example@localhost/",
    " /upload",
]


@pytest.mark.parametrize("target", OPEN_REDIRECT_PAYLOADS)
def test_safe_next_unit_rejects_external_and_malformed_targets(target):
    assert _safe_next(target) is None


@pytest.mark.parametrize("target", OPEN_REDIRECT_PAYLOADS)
def test_login_next_param_blocks_open_redirect(sec_app, target):
    client = sec_app.test_client()
    get_resp = client.get("/login", query_string={"next": target})
    assert get_resp.status_code == 200
    html = get_resp.get_data(as_text=True)

    action_match = re.search(r'<form[^>]+action="([^"]+)"', html)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert action_match and csrf_match
    assert action_match.group(1) == "/login"

    post_resp = client.post(
        "/login",
        query_string={"next": target},
        data={
            "username": ADMIN_USER,
            "password": ADMIN_PASS,
            "csrf_token": csrf_match.group(1),
        },
    )
    assert post_resp.status_code == 302
    location = post_resp.headers["Location"]
    parsed = urlsplit(location)
    assert parsed.scheme == ""
    assert parsed.netloc == ""
    assert location == "/"


@pytest.mark.parametrize("safe_target", ["/upload", "/?tab=signals", "/upload?view=recent"])
def test_login_next_param_allows_safe_relative_paths(sec_app, safe_target):
    client = sec_app.test_client()
    token = _login_csrf(client)
    post_resp = client.post(
        "/login",
        query_string={"next": safe_target},
        data={
            "username": ADMIN_USER,
            "password": ADMIN_PASS,
            "csrf_token": token,
        },
    )
    assert post_resp.status_code == 302
    assert post_resp.headers["Location"] == safe_target


# ---------------------------------------------------------------------------
# 4. Path-traversal protection matrix
# ---------------------------------------------------------------------------

OUTPUT_TRAVERSAL_PATHS = [
    "/output/../../config/system_config.json",
    "/output/../../../etc/passwd",
    "/output/%2e%2e/%2e%2e/config/system_config.json",
    "/output/%2e%2e%2f%2e%2e%2fconfig%2fsystem_config.json",
    "/output/..%5c..%5cconfig%5csystem_config.json",
    "/output/legit_sample.mp4%00.txt",
    "/output/%00",
    "/output//etc/passwd",
    "/output/%2fetc%2fpasswd",
    "/output/.",
    "/output/..",
]


@pytest.mark.parametrize("raw_path", OUTPUT_TRAVERSAL_PATHS)
def test_output_endpoint_blocks_path_traversal(admin_session, raw_path):
    client, _csrf = admin_session
    resp = client.get(raw_path, follow_redirects=True)
    assert resp.status_code in (400, 404, 500)
    assert resp.status_code != 200
    body = resp.get_data().decode("utf-8", errors="ignore")
    assert "root:x:" not in body
    assert "camera_source" not in body


@pytest.mark.parametrize(
    "malicious_filename",
    [
        "../../escape.mp4",
        "../../../etc/passwd.mp4",
        "%2e%2e%2fescape.mp4",
        "/etc/passwd.mp4",
        "evil\x00.mp4",
        "../../config/system_config.json",
        "..\\..\\escape.mp4",
    ],
)
def test_upload_endpoint_blocks_traversal_filenames(sec_app, admin_session, malicious_filename):
    client, csrf = admin_session
    uploads_dir = Path(sec_app.extensions["traffic"]["config"]["uploads"]["dir"])
    parent_dir = uploads_dir.parent
    before_parent_files = {p.name for p in parent_dir.iterdir()}

    resp = client.post(
        "/upload",
        data={"video": (io.BytesIO(b"not-a-valid-video-stream"), malicious_filename)},
        headers={"X-CSRF-Token": csrf},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.is_json
    assert {p.name for p in parent_dir.iterdir()} == before_parent_files
    assert list(uploads_dir.iterdir()) == []


@pytest.mark.parametrize(
    "raw_path",
    [
        "/snapshot.jpg/../../etc/passwd",
        "/snapshot.jpg/%2e%2e/%2e%2e/config/system_config.json",
        "/snapshot.jpg%00.png",
    ],
)
def test_snapshot_endpoint_rejects_traversal_suffixes(admin_session, raw_path):
    client, _csrf = admin_session
    resp = client.get(raw_path)
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 5. XSS / injection payloads matrix
# ---------------------------------------------------------------------------

XSS_PAYLOADS = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "'><svg/onload=alert(1)>",
    "javascript:alert(1)",
    "{{7*7}}",
]


@pytest.mark.parametrize("payload", XSS_PAYLOADS)
def test_override_rejects_malicious_lane_name_as_safe_json(admin_session, payload):
    client, csrf = admin_session
    resp = client.post(
        "/api/override",
        json={"lane": payload, "duration": 15, "reason": payload},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 400
    assert resp.mimetype == "application/json"
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    data = resp.get_json()
    assert "unknown lane" in data["error"]


@pytest.mark.parametrize("payload", XSS_PAYLOADS)
def test_login_does_not_reflect_malicious_username_in_html(anon_client, payload):
    token = _login_csrf(anon_client)
    resp = anon_client.post(
        "/login",
        data={"username": payload, "password": "WrongPassword!123", "csrf_token": token},
    )
    assert resp.status_code == 401
    html = resp.get_data(as_text=True)
    assert payload not in html
    assert "<script>" not in html
    assert "onerror=" not in html
    assert "onload=" not in html


@pytest.mark.parametrize(
    "payload,forbidden_raw",
    [
        ("<script>alert(1)</script>", "<script>alert(1)</script>"),
        ('"><img src=x onerror=alert(1)>', "<img src=x onerror=alert(1)>"),
        ("'><svg/onload=alert(1)>", "<svg/onload=alert(1)>"),
        ("{{7*7}}", "49"),
    ],
)
def test_malicious_username_is_escaped_in_html_and_safe_in_json(sec_app, admin_session, payload, forbidden_raw):
    admin_client, admin_csrf = admin_session
    username = f"xss_{payload}"
    password = "SafeUserPass!123"

    create_resp = admin_client.post(
        "/api/users",
        json={"username": username, "password": password, "role": "viewer"},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert create_resp.status_code == 201
    assert create_resp.mimetype == "application/json"

    # Listing users returns safe JSON with nosniff.
    list_resp = admin_client.get("/api/users")
    assert list_resp.status_code == 200
    assert list_resp.mimetype == "application/json"
    assert list_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert any(u["username"] == username for u in list_resp.get_json()["users"])

    # Rendering the dashboard as that user must HTML-escape the username and never evaluate SSTI.
    xss_client = _login_as(sec_app, username, password)
    page = xss_client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    if payload == "{{7*7}}":
        assert "xss_{{7*7}}" in html
        assert "xss_49" not in html
    else:
        assert forbidden_raw not in html


@pytest.mark.parametrize("payload", XSS_PAYLOADS)
def test_query_parameters_do_not_reflect_raw_xss(anon_client, admin_session, payload):
    admin_client, _csrf = admin_session

    login_resp = anon_client.get("/login", query_string={"next": payload})
    assert login_resp.status_code == 200
    login_html = login_resp.get_data(as_text=True)
    assert "<script>" not in login_html
    assert "onerror=" not in login_html
    assert "onload=" not in login_html

    index_resp = admin_client.get("/", query_string={"password": payload})
    assert index_resp.status_code == 200
    index_html = index_resp.get_data(as_text=True)
    assert "<script>alert(1)</script>" not in index_html
    assert "onerror=alert(1)" not in index_html
    assert "onload=alert(1)" not in index_html

    audit_resp = admin_client.get("/api/audit", query_string={"limit": payload})
    assert audit_resp.status_code == 400
    assert audit_resp.mimetype == "application/json"
    assert payload not in audit_resp.get_data(as_text=True)

    stats_resp = admin_client.get("/api/stats", query_string={"compact": payload})
    assert stats_resp.status_code == 200
    assert stats_resp.mimetype == "application/json"
    assert payload not in stats_resp.get_data(as_text=True)

    job_resp = admin_client.get(f"/api/jobs/{quote(payload, safe='')}")
    assert job_resp.status_code == 404
    assert job_resp.mimetype == "application/json"
    assert payload not in job_resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# 6. Session cookie hardening & logout invalidation
# ---------------------------------------------------------------------------


def test_session_cookie_flags_httponly_and_samesite(sec_app):
    assert sec_app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert sec_app.config["SESSION_COOKIE_SAMESITE"] in ("Lax", "Strict")

    client = sec_app.test_client()
    token = _login_csrf(client)
    resp = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
    )
    assert resp.status_code == 302

    set_cookies = resp.headers.getlist("Set-Cookie")
    session_cookies = [hdr for hdr in set_cookies if hdr.startswith("session=")]
    assert session_cookies, "Expected Set-Cookie header for session on login"
    cookie_header = session_cookies[-1]
    assert "HttpOnly" in cookie_header
    assert re.search(r"SameSite=(Lax|Strict)", cookie_header), cookie_header


def test_session_cookie_secure_flag_when_env_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("TRAFFIC_COOKIE_SECURE", "1")
    secure_app = _build_app(tmp_path, monkeypatch)
    try:
        assert secure_app.config["SESSION_COOKIE_SECURE"] is True
        client = secure_app.test_client()
        token = _login_csrf(client)
        resp = client.post(
            "/login",
            data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
            base_url="https://localhost",
        )
        assert resp.status_code == 302
        session_cookies = [hdr for hdr in resp.headers.getlist("Set-Cookie") if hdr.startswith("session=")]
        assert session_cookies
        assert "Secure" in session_cookies[-1]
        assert "HttpOnly" in session_cookies[-1]
    finally:
        secure_app.extensions["traffic"]["worker"].stop()


def test_logout_invalidates_session_cookie_and_blocks_replay(sec_app):
    client = _login_as(sec_app, OPERATOR_USER, OPERATOR_PASS)
    assert client.get("/api/stats").status_code == 200

    with client.session_transaction() as sess:
        sid = sess.get("sid")
    assert sid

    csrf = _page_csrf(client)
    captured = client.get_cookie("session")
    assert captured is not None

    # Logout must require CSRF and redirect to /login.
    assert client.post("/logout").status_code == 403
    logout_resp = client.post("/logout", data={"csrf_token": csrf})
    assert logout_resp.status_code == 302
    assert "/login" in logout_resp.headers["Location"]

    # Server-side session row must be revoked.
    db = sec_app.extensions["traffic"]["system"].db
    assert db.get_active_session(sid) is None

    # Same client can no longer access protected API or HTML routes.
    assert client.get("/api/stats").status_code == 401
    root_resp = client.get("/")
    assert root_resp.status_code == 302
    assert "/login" in root_resp.headers["Location"]

    # Replaying the captured pre-logout cookie on a fresh client is rejected.
    replay = sec_app.test_client()
    replay.set_cookie("session", captured.value)
    assert replay.get("/api/stats").status_code == 401

    replay.set_cookie("session", captured.value)
    replay_html = replay.get("/")
    assert replay_html.status_code == 302
    assert "/login" in replay_html.headers["Location"]
