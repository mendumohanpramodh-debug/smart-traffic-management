"""Tests for role-gated signal controls, read-only guidance, and the action-feedback bar."""

from __future__ import annotations

import threading

import pytest
from werkzeug.serving import make_server

from core.security import hash_password
from tests.conftest import login, page_csrf


def _create_user(app, username: str, password: str, role: str) -> None:
    db = app.extensions["traffic"]["system"].db
    db.create_user(username, hash_password(password), role)


def test_viewer_html_disables_clear_button_shows_guidance_and_omits_banner_clear(app, client):
    _create_user(app, "viewer1", "ViewerPass!123", "viewer")
    login(client, "viewer1", "ViewerPass!123")

    body = client.get("/").get_data(as_text=True)

    # Action-feedback bar is rendered hidden directly beneath .statusbar
    statusbar_end = body.index("</section>", body.index('<section class="statusbar">'))
    feedback_start = body.index('<div id="action-feedback" class="alert alert-error action-feedback hidden" role="alert" aria-live="off">')
    assert feedback_start > statusbar_end
    assert body[statusbar_end + len("</section>") : feedback_start].strip() == ""
    assert 'id="action-feedback-dismiss"' in body

    # Emergency banner omits #clear-emergency for viewers
    assert '<div id="emergency-banner" class="banner hidden" role="alert" aria-live="off">' in body
    assert 'id="clear-emergency"' not in body

    # Signals panel renders disabled #clear-emergency-2 with aria-disabled and visible read-only note
    assert (
        '<button id="clear-emergency-2" class="btn btn-small btn-ghost" type="button" '
        'disabled aria-disabled="true" aria-describedby="signals-readonly-note">Clear priority</button>'
        in body
    )
    assert 'id="signals-readonly-note"' in body
    assert "Read-only view:" in body


def test_operator_html_renders_clear_controls_and_omits_readonly_note(app, client):
    _create_user(app, "operator1", "OperatorPass!123", "operator")
    login(client, "operator1", "OperatorPass!123")

    body = client.get("/").get_data(as_text=True)

    assert '<button id="clear-emergency" class="btn btn-small btn-ghost" type="button">Clear</button>' in body
    assert (
        '<button id="clear-emergency-2" class="btn btn-small btn-ghost" type="button" '
        'disabled aria-disabled="true">Clear priority</button>'
        in body
    )
    assert 'id="signals-readonly-note"' not in body


def test_viewer_still_blocked_server_side_on_override_endpoints(app, client):
    _create_user(app, "viewer1", "ViewerPass!123", "viewer")
    login(client, "viewer1", "ViewerPass!123")
    csrf = page_csrf(client)

    override_res = client.post(
        "/api/override",
        json={"lane": "north", "duration": 30},
        headers={"X-CSRF-Token": csrf},
    )
    assert override_res.status_code == 403

    clear_res = client.post(
        "/api/override/clear",
        json={},
        headers={"X-CSRF-Token": csrf},
    )
    assert clear_res.status_code == 403


def test_browser_viewer_and_operator_controls_and_action_feedback_bar(app):
    """End-to-end Playwright check for viewer read-only state, operator toggling, and persistent error bar."""
    sync_api = pytest.importorskip("playwright.sync_api")

    _create_user(app, "viewer1", "ViewerPass!123", "viewer")
    _create_user(app, "operator1", "OperatorPass!123", "operator")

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
                # 1. Viewer session: disabled controls, read-only guidance, no clear request sent
                viewer_ctx = browser.new_context(viewport={"width": 1280, "height": 900})
                viewer_page = viewer_ctx.new_page()
                clear_requests: list[str] = []
                viewer_page.on(
                    "request",
                    lambda req: clear_requests.append(req.url) if "/api/override" in req.url else None,
                )

                viewer_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                viewer_page.fill('input[name="username"]', "viewer1")
                viewer_page.fill('input[name="password"]', "ViewerPass!123")
                viewer_page.click('button[type="submit"]')
                viewer_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                viewer_page.wait_for_selector("#signal-grid .signal-card")

                # Wait for initial stats poll to complete
                viewer_page.wait_for_function(
                    "() => document.querySelector('#status-text').textContent !== 'connecting…'"
                )

                assert viewer_page.locator("#clear-emergency").count() == 0
                assert viewer_page.locator(".override").count() == 0
                assert viewer_page.locator("#signals-readonly-note").is_visible()
                assert viewer_page.locator("#clear-emergency-2").is_disabled()
                assert viewer_page.locator("#clear-emergency-2").get_attribute("aria-disabled") == "true"

                # Even when an emergency override is active server-side, viewer button stays disabled
                system = app.extensions["traffic"]["system"]
                system.signal_controller.force_green("north", 30, reason="test emergency")
                viewer_page.wait_for_function(
                    "() => !document.querySelector('#emergency-banner').classList.contains('hidden')"
                )
                assert viewer_page.locator("#clear-emergency").count() == 0
                assert viewer_page.locator("#clear-emergency-2").is_disabled()
                assert viewer_page.locator("#clear-emergency-2").get_attribute("aria-disabled") == "true"

                # Even if disabled attribute is tampered in DOM, click listener is guarded by canOperate
                viewer_page.evaluate(
                    "() => { const btn = document.getElementById('clear-emergency-2'); btn.disabled = false; btn.click(); }"
                )
                viewer_page.wait_for_timeout(200)
                assert clear_requests == []
                system.signal_controller.clear_emergency()
                viewer_ctx.close()

                # 2. Operator session: dynamic enable/disable and persistent action-feedback bar
                op_ctx = browser.new_context(viewport={"width": 1280, "height": 900})
                op_page = op_ctx.new_page()

                op_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                op_page.fill('input[name="username"]', "operator1")
                op_page.fill('input[name="password"]', "OperatorPass!123")
                op_page.click('button[type="submit"]')
                op_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                op_page.wait_for_selector("#signal-grid .override")
                op_page.wait_for_function(
                    "() => document.querySelector('#status-text').textContent !== 'connecting…'"
                )

                # Initially no emergency -> #clear-emergency-2 disabled
                assert op_page.locator("#signals-readonly-note").count() == 0
                assert op_page.locator("#clear-emergency-2").is_disabled()
                assert op_page.locator("#action-feedback").is_hidden()

                # Trigger Priority 30s -> #clear-emergency-2 becomes enabled
                op_page.locator("#signal-grid .override").first.click()
                op_page.wait_for_function(
                    "() => !document.getElementById('clear-emergency-2').disabled"
                )
                assert op_page.locator("#clear-emergency-2").get_attribute("aria-disabled") is None
                assert op_page.locator("#emergency-banner").is_visible()

                # Simulate clear failure and verify error persists across multiple 1-second polls
                def fail_clear(route):
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body='{"error": "signal controller busy"}',
                    )

                op_page.route("**/api/override/clear", fail_clear)
                status_before = op_page.locator("#status-text").text_content()

                op_page.locator("#clear-emergency-2").click()
                op_page.wait_for_selector("#action-feedback:not(.hidden)")
                assert "Clear failed: signal controller busy" in op_page.locator("#action-feedback-text").text_content()
                assert op_page.locator("#status-text").text_content() == status_before

                # Verify assertive live-region announcement
                op_page.wait_for_function(
                    "() => document.getElementById('live-region-assertive').textContent.includes('Clear failed: signal controller busy')"
                )

                # Wait > 2.2 seconds (multiple 1-second refresh() polls) and verify error persists
                op_page.wait_for_timeout(2300)
                assert op_page.locator("#action-feedback").is_visible()
                assert "Clear failed: signal controller busy" in op_page.locator("#action-feedback-text").text_content()
                assert op_page.locator("#status-text").text_content() == status_before

                # Dismiss button hides the error bar
                op_page.locator("#action-feedback-dismiss").click()
                assert op_page.locator("#action-feedback").is_hidden()

                # Trigger failed override, then verify a subsequent successful clear hides the error bar
                op_page.unroute("**/api/override/clear", fail_clear)

                def fail_override(route):
                    route.fulfill(
                        status=503,
                        content_type="application/json",
                        body='{"error": "override unavailable"}',
                    )

                op_page.route("**/api/override", fail_override)
                op_page.locator("#signal-grid .override").first.click()
                op_page.wait_for_selector("#action-feedback:not(.hidden)")
                assert "Override failed: override unavailable" in op_page.locator("#action-feedback-text").text_content()
                assert op_page.locator("#status-text").text_content() == status_before

                # Subsequent successful clear hides the error bar and disables #clear-emergency-2
                op_page.unroute("**/api/override", fail_override)
                op_page.locator("#clear-emergency-2").click()
                op_page.wait_for_function(
                    "() => document.getElementById('action-feedback').classList.contains('hidden')"
                )
                op_page.wait_for_function(
                    "() => document.getElementById('clear-emergency-2').disabled"
                )
                assert op_page.locator("#clear-emergency-2").get_attribute("aria-disabled") == "true"

                op_ctx.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
