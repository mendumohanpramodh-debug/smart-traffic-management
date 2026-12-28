from __future__ import annotations

import json
import re
import threading
from html.parser import HTMLParser
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from core.security import hash_password
from tests.conftest import login

STYLE_CSS = Path(__file__).resolve().parent.parent / "dashboard" / "static" / "css" / "style.css"


class _TopnavParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_topnav = False
        self._current: dict[str, str | None] | None = None
        self.links: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "nav" and "topnav" in (attr_map.get("class") or "").split():
            self._in_topnav = True
        elif tag == "a" and self._in_topnav:
            self._current = {
                "href": attr_map.get("href"),
                "class": attr_map.get("class"),
                "aria-current": attr_map.get("aria-current"),
                "text": "",
            }

    def handle_endtag(self, tag: str) -> None:
        if tag == "nav" and self._in_topnav:
            self._in_topnav = False
        elif tag == "a" and self._current is not None:
            self._current["text"] = (self._current["text"] or "").strip()
            self.links.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"] = (self._current["text"] or "") + data


def _topnav_links(html: str) -> dict[str, dict[str, str | None]]:
    parser = _TopnavParser()
    parser.feed(html)
    return {link["text"]: link for link in parser.links}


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
    for path in ("/", "/upload", "/does-not-exist"):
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


def test_index_signal_error_alert_markup_and_role_gated_clear_controls(app, admin_client):
    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer_a11y", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator_a11y", hash_password("OperatorPass!123"), "operator")

    viewer_client = login(app.test_client(), "viewer_a11y", "ViewerPass!123")
    operator_client = login(app.test_client(), "operator_a11y", "OperatorPass!123")

    viewer_html = viewer_client.get("/").get_data(as_text=True)
    assert 'id="emergency-banner"' in viewer_html
    assert 'id="clear-emergency"' not in viewer_html
    assert 'id="clear-emergency-2"' not in viewer_html
    assert (
        '<div id="signal-error" class="alert alert-error alert-dismissible hidden" role="alert" aria-live="off">'
        in viewer_html
    )
    assert 'id="signal-error-dismiss"' in viewer_html
    assert 'aria-label="Dismiss error"' in viewer_html

    for client_for_role in (operator_client, admin_client):
        html = client_for_role.get("/").get_data(as_text=True)
        assert 'id="clear-emergency"' in html
        assert 'id="clear-emergency-2"' in html
        assert (
            '<div id="signal-error" class="alert alert-error alert-dismissible hidden" role="alert" aria-live="off">'
            in html
        )


def test_dashboard_role_controls_and_persistent_signal_error_alert(app):
    sync_api = pytest.importorskip("playwright.sync_api")

    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer_e2e", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator_e2e", hash_password("OperatorPass!123"), "operator")

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        with sync_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except Exception as exc:  # pragma: no cover - skip when browser binary is unavailable
                pytest.skip(f"Playwright Chromium browser unavailable: {exc}")

            try:
                # 1. Read-only viewer sees zero override or clear buttons.
                viewer_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                viewer_page = viewer_ctx.new_page()
                viewer_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                viewer_page.fill('input[name="username"]', "viewer_e2e")
                viewer_page.fill('input[name="password"]', "ViewerPass!123")
                viewer_page.click('button[type="submit"]')
                viewer_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                viewer_page.wait_for_selector("#signal-grid .signal-card")

                assert viewer_page.locator("#clear-emergency").count() == 0
                assert viewer_page.locator("#clear-emergency-2").count() == 0
                assert viewer_page.locator("#signal-grid .override").count() == 0
                viewer_ctx.close()

                # 2. Operator sees controls, persistent panel alert on failure, and live status pill.
                op_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                op_page = op_ctx.new_page()

                stats_polls = {"count": 0}

                def handle_stats(route):
                    stats_polls["count"] += 1
                    resp = route.fetch()
                    data = resp.json()
                    data.setdefault("worker", {})["running"] = True
                    data.setdefault("detector", {})["available"] = True
                    route.fulfill(
                        status=resp.status,
                        content_type="application/json",
                        body=json.dumps(data),
                    )

                op_page.route("**/api/stats*", handle_stats)

                op_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                op_page.fill('input[name="username"]', "operator_e2e")
                op_page.fill('input[name="password"]', "OperatorPass!123")
                op_page.click('button[type="submit"]')
                op_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                op_page.wait_for_selector("#signal-grid .override")
                op_page.wait_for_function("() => document.getElementById('status-text').textContent === 'live'")

                assert op_page.locator("#clear-emergency").count() == 1
                assert op_page.locator("#clear-emergency-2").count() == 1
                assert op_page.locator("#signal-grid .override").count() > 0

                # Fail POST /api/override and verify alert persists across >2 poll cycles.
                op_page.route(
                    "**/api/override",
                    lambda route: route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"error": "controller busy"}),
                    ),
                )

                polls_before = stats_polls["count"]
                op_page.locator("#signal-grid .override").first.click()
                op_page.wait_for_selector("#signal-error:not(.hidden)")

                assert op_page.locator("#signal-error-text").text_content() == "Override failed: controller busy"
                assert op_page.locator("#status-text").text_content() == "live"
                op_page.wait_for_function(
                    "() => document.getElementById('live-region-assertive').textContent === 'Override failed: controller busy'"
                )

                # Wait for at least two 1-second poll cycles.
                op_page.wait_for_timeout(2400)
                assert stats_polls["count"] >= polls_before + 2
                assert op_page.locator("#signal-error").is_visible()
                assert op_page.locator("#signal-error-text").text_content() == "Override failed: controller busy"
                assert op_page.locator("#status-text").text_content() == "live"

                # Dismiss button is keyboard focusable and hides the alert.
                op_page.locator("#signal-error-dismiss").focus()
                assert op_page.evaluate("() => document.activeElement && document.activeElement.id") == "signal-error-dismiss"
                op_page.keyboard.press("Enter")
                op_page.wait_for_selector("#signal-error.hidden", state="attached")
                assert not op_page.locator("#signal-error").is_visible()

                # Fail POST /api/override/clear, then verify a subsequent successful override hides the alert.
                op_page.unroute("**/api/override")
                op_page.route(
                    "**/api/override/clear",
                    lambda route: route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"error": "clear unavailable"}),
                    ),
                )

                op_page.locator("#clear-emergency-2").click()
                op_page.wait_for_selector("#signal-error:not(.hidden)")
                assert op_page.locator("#signal-error-text").text_content() == "Clear failed: clear unavailable"
                assert op_page.locator("#status-text").text_content() == "live"

                # Verify mobile 320px viewport has no horizontal overflow with visible error alert.
                op_page.set_viewport_size({"width": 320, "height": 800})
                dims = op_page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
                )
                assert dims["sw"] <= dims["cw"], f"Visible signal error overflowed at 320px: {dims}"

                op_page.set_viewport_size({"width": 1280, "height": 800})
                op_page.locator("#signal-grid .override").first.click()
                op_page.wait_for_selector("#signal-error.hidden", state="attached")
                assert not op_page.locator("#signal-error").is_visible()
                op_ctx.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_topnav_active_state_and_audit_anchor_for_admin(admin_client):
    index_links = _topnav_links(admin_client.get("/").get_data(as_text=True))
    assert set(index_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert "active" in (index_links["Live"]["class"] or "").split()
    assert index_links["Live"]["aria-current"] == "page"
    assert "active" not in (index_links["Analyse video"]["class"] or "").split()
    assert index_links["Analyse video"]["aria-current"] is None
    assert index_links["Alerts"]["href"] == "/#alerts"
    assert "active" not in (index_links["Alerts"]["class"] or "").split()
    assert index_links["Alerts"]["aria-current"] is None
    assert index_links["Audit"]["href"] == "/#audit"
    assert "active" not in (index_links["Audit"]["class"] or "").split()
    assert index_links["Audit"]["aria-current"] is None

    upload_links = _topnav_links(admin_client.get("/upload").get_data(as_text=True))
    assert set(upload_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert "active" not in (upload_links["Live"]["class"] or "").split()
    assert upload_links["Live"]["aria-current"] is None
    assert "active" in (upload_links["Analyse video"]["class"] or "").split()
    assert upload_links["Analyse video"]["aria-current"] == "page"
    assert upload_links["Alerts"]["href"] == "/#alerts"
    assert "active" not in (upload_links["Alerts"]["class"] or "").split()
    assert upload_links["Alerts"]["aria-current"] is None
    assert upload_links["Audit"]["href"] == "/#audit"
    assert "active" not in (upload_links["Audit"]["class"] or "").split()
    assert upload_links["Audit"]["aria-current"] is None

    not_found = admin_client.get("/does-not-exist")
    assert not_found.status_code == 404
    not_found_links = _topnav_links(not_found.get_data(as_text=True))
    assert set(not_found_links) == {"Live", "Analyse video", "Alerts", "Audit"}
    assert not_found_links["Alerts"]["href"] == "/#alerts"
    assert not_found_links["Audit"]["href"] == "/#audit"
    for link in not_found_links.values():
        assert "active" not in (link["class"] or "").split()
        assert link["aria-current"] is None


def test_topnav_active_state_and_links_for_non_admin_roles(app):
    db = app.extensions["traffic"]["system"].db
    db.create_user("operator1", hash_password("OperatorPass!123"), "operator")
    db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")

    operator = app.test_client()
    login(operator, "operator1", "OperatorPass!123")

    op_index_links = _topnav_links(operator.get("/").get_data(as_text=True))
    assert set(op_index_links) == {"Live", "Analyse video"}
    assert "active" in (op_index_links["Live"]["class"] or "").split()
    assert op_index_links["Live"]["aria-current"] == "page"
    assert "active" not in (op_index_links["Analyse video"]["class"] or "").split()
    assert op_index_links["Analyse video"]["aria-current"] is None

    op_upload_links = _topnav_links(operator.get("/upload").get_data(as_text=True))
    assert set(op_upload_links) == {"Live", "Analyse video"}
    assert "active" not in (op_upload_links["Live"]["class"] or "").split()
    assert op_upload_links["Live"]["aria-current"] is None
    assert "active" in (op_upload_links["Analyse video"]["class"] or "").split()
    assert op_upload_links["Analyse video"]["aria-current"] == "page"

    viewer = app.test_client()
    login(viewer, "viewer1", "ViewerPass!123")

    viewer_index_links = _topnav_links(viewer.get("/").get_data(as_text=True))
    assert set(viewer_index_links) == {"Live"}
    assert "active" in (viewer_index_links["Live"]["class"] or "").split()
    assert viewer_index_links["Live"]["aria-current"] == "page"

    not_found = viewer.get("/does-not-exist")
    assert not_found.status_code == 404
    viewer_404_links = _topnav_links(not_found.get_data(as_text=True))
    assert set(viewer_404_links) == {"Live"}
    assert "active" not in (viewer_404_links["Live"]["class"] or "").split()
    assert viewer_404_links["Live"]["aria-current"] is None


def test_panel_audit_sets_scroll_margin_top():
    css = STYLE_CSS.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\.panel-audit\s*\{([^}]*)\}", css)
    assert match is not None, ".panel-audit rule not found in style.css"
    assert re.search(r"\bscroll-margin-top\s*:\s*[1-9]\d*(px|rem)\b", match.group(1)), (
        ".panel-audit must set scroll-margin-top so sticky .topbar does not cover the Audit trail heading"
    )

