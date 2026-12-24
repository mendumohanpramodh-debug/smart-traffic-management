from __future__ import annotations

import re


def test_login_error_uses_alert_role(client):
    html = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    response = client.post(
        "/login",
        data={"username": "admin", "password": "wrong", "csrf_token": token},
    )
    assert response.status_code == 401
    body = response.get_data(as_text=True)
    assert 'class="alert alert-error" role="alert"' in body
    assert "Invalid username or password." in body


def test_base_live_regions_mounted_on_authenticated_and_error_pages(admin_client):
    for path in ("/", "/upload", "/audit", "/does-not-exist"):
        body = admin_client.get(path).get_data(as_text=True)
        assert (
            '<div id="live-region-polite" class="sr-only" role="status" aria-live="polite" aria-atomic="true"></div>'
            in body
        )
        assert (
            '<div id="live-region-assertive" class="sr-only" role="alert" aria-live="assertive" aria-atomic="true"></div>'
            in body
        )
        assert body.index('id="live-region-polite"') < body.index("js/app.js")
        assert body.index('id="live-region-assertive"') < body.index("js/app.js")


def test_index_semantic_roles_and_password_feedback_alerts(admin_client):
    body = admin_client.get("/").get_data(as_text=True)
    assert '<strong id="status-text" role="status" aria-live="off">' in body
    assert '<div id="emergency-banner" class="banner hidden" role="alert" aria-live="off">' in body

    changed = admin_client.get("/?password=changed").get_data(as_text=True)
    assert '<div class="alert alert-success" role="status">Password changed.</div>' in changed

    wrong = admin_client.get("/?password=wrong").get_data(as_text=True)
    assert '<div class="alert alert-error" role="alert">Current password is incorrect.</div>' in wrong

    invalid = admin_client.get("/?password=invalid").get_data(as_text=True)
    assert (
        '<div class="alert alert-error" role="alert">'
        "New password must be at least 10 characters and match the confirmation.</div>"
        in invalid
    )


def test_upload_semantic_roles_and_no_live_on_elapsed_status(admin_client):
    body = admin_client.get("/upload").get_data(as_text=True)
    assert '<span id="upload-status" class="muted"></span>' in body
    assert '<div id="result-panel" class="result hidden" role="status" aria-live="off">' in body
    assert '<div id="upload-error" class="alert alert-error hidden" role="alert" aria-live="off"></div>' in body


def test_topnav_active_state_and_aria_current_across_routes(admin_client, app):
    from core.security import hash_password
    from tests.conftest import login

    def nav_html(response) -> str:
        match = re.search(r'<nav class="topnav" aria-label="Primary">(.*?)</nav>', response.get_data(as_text=True), re.S)
        assert match is not None
        return match.group(1)

    home_nav = nav_html(admin_client.get("/"))
    assert '<a href="/" class="active" aria-current="page">Live</a>' in home_nav
    assert '<a href="/upload">Analyse video</a>' in home_nav
    assert '<a href="/audit">Audit</a>' in home_nav

    upload_nav = nav_html(admin_client.get("/upload"))
    assert '<a href="/">Live</a>' in upload_nav
    assert '<a href="/upload" class="active" aria-current="page">Analyse video</a>' in upload_nav
    assert '<a href="/audit">Audit</a>' in upload_nav

    audit_nav = nav_html(admin_client.get("/audit"))
    assert '<a href="/">Live</a>' in audit_nav
    assert '<a href="/upload">Analyse video</a>' in audit_nav
    assert '<a href="/audit" class="active" aria-current="page">Audit</a>' in audit_nav

    not_found_nav = nav_html(admin_client.get("/does-not-exist"))
    assert 'class="active"' not in not_found_nav
    assert 'aria-current="page"' not in not_found_nav
    assert '<a href="/">Live</a>' in not_found_nav
    assert '<a href="/upload">Analyse video</a>' in not_found_nav
    assert '<a href="/audit">Audit</a>' in not_found_nav

    app.extensions["traffic"]["system"].db.create_user("op_nav", hash_password("OperatorPass!123"), "operator")
    op = app.test_client()
    login(op, "op_nav", "OperatorPass!123")
    forbidden_resp = op.get("/audit")
    assert forbidden_resp.status_code == 403
    forbidden_nav = nav_html(forbidden_resp)
    assert 'class="active"' not in forbidden_nav
    assert 'aria-current="page"' not in forbidden_nav
    assert '<a href="/">Live</a>' in forbidden_nav
    assert '<a href="/upload">Analyse video</a>' in forbidden_nav
    assert 'href="/audit"' not in forbidden_nav
