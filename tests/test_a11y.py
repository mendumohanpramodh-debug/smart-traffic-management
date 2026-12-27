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
    for path in ("/", "/upload", "/account", "/does-not-exist"):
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
    assert 'id="account"' not in body
    assert 'name="current_password"' not in body
    assert 'name="new_password"' not in body

    changed = admin_client.get("/account?password=changed").get_data(as_text=True)
    assert '<div class="alert alert-success" role="status">Password changed.</div>' in changed

    wrong = admin_client.get("/account?password=wrong").get_data(as_text=True)
    assert '<div class="alert alert-error" role="alert">Current password is incorrect.</div>' in wrong

    invalid = admin_client.get("/account?password=invalid").get_data(as_text=True)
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
