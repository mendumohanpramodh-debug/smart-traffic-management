"""Tests for centralized role capabilities and the shared toast notification system."""

from __future__ import annotations

import json
import threading

import pytest
from werkzeug.serving import make_server

from core.security import hash_password
from tests.conftest import login, page_csrf


def _create_user(app, username: str, password: str, role: str) -> None:
    db = app.extensions["traffic"]["system"].db
    db.create_user(username, hash_password(password), role)


def _client_for_role(app, username: str, password: str, role: str):
    _create_user(app, username, password, role)
    client = app.test_client()
    return login(client, username=username, password=password)


def test_capabilities_and_controls_for_viewer_operator_and_admin(app, admin_client):
    viewer_client = _client_for_role(app, "viewer1", "ViewerPass!123", "viewer")
    operator_client = _client_for_role(app, "operator1", "OperatorPass!123", "operator")

    # Viewer: can_operate=false, can_admin=false, no override/clear/upload/audit controls
    viewer_html = viewer_client.get("/").get_data(as_text=True)
    assert 'data-can-operate="false"' in viewer_html
    assert 'data-can-admin="false"' in viewer_html
    assert 'id="clear-emergency"' not in viewer_html
    assert 'id="clear-emergency-2"' not in viewer_html
    assert "Analyse video" not in viewer_html
    assert 'href="/#audit"' not in viewer_html
    assert 'id="audit"' not in viewer_html

    # Server-side @login_required("operator") remains enforced for viewers
    viewer_csrf = page_csrf(viewer_client)
    override_res = viewer_client.post(
        "/api/override",
        json={"lane": "north", "duration": 30},
        headers={"X-CSRF-Token": viewer_csrf},
    )
    assert override_res.status_code == 403
    clear_res = viewer_client.post(
        "/api/override/clear",
        json={},
        headers={"X-CSRF-Token": viewer_csrf},
    )
    assert clear_res.status_code == 403

    # Operator: can_operate=true, can_admin=false, sees clear & upload, not audit
    operator_html = operator_client.get("/").get_data(as_text=True)
    assert 'data-can-operate="true"' in operator_html
    assert 'data-can-admin="false"' in operator_html
    assert 'id="clear-emergency"' in operator_html
    assert 'id="clear-emergency-2"' in operator_html
    assert "Analyse video" in operator_html
    assert 'href="/#audit"' not in operator_html
    assert 'id="audit"' not in operator_html

    # Admin: can_operate=true, can_admin=true, sees all controls including audit
    admin_html = admin_client.get("/").get_data(as_text=True)
    assert 'data-can-operate="true"' in admin_html
    assert 'data-can-admin="true"' in admin_html
    assert 'id="clear-emergency"' in admin_html
    assert 'id="clear-emergency-2"' in admin_html
    assert "Analyse video" in admin_html
    assert 'href="/#audit"' in admin_html
    assert 'id="audit"' in admin_html


def test_toast_region_mounted_on_base_pages_before_app_js(admin_client):
    for path in ("/", "/upload", "/does-not-exist"):
        body = admin_client.get(path).get_data(as_text=True)
        assert '<div id="toast-region" class="toast-region" role="region" aria-label="Notifications"></div>' in body
        assert body.index('id="toast-region"') < body.index("js/app.js")


def test_viewer_ui_and_operator_toast_persistence_and_dismissal(app):
    """End-to-end Playwright verification of viewer gating, persistent error toasts, and dismissal."""
    sync_api = pytest.importorskip("playwright.sync_api")

    _create_user(app, "viewer_pw", "ViewerPass!123", "viewer")
    _create_user(app, "operator_pw", "OperatorPass!123", "operator")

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
                # 1. Viewer sees no override or clear controls even when emergency is active
                viewer_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                viewer_page = viewer_ctx.new_page()
                viewer_page.route(
                    "**/api/stats*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "worker": {"running": True, "source": "demo"},
                                "detector": {"name": "yolo11n", "device": "cpu"},
                                "updated_at": "2026-12-24T12:00:00Z",
                                "fps": 12.0,
                                "vehicles_current_frame": 4,
                                "vehicles_total": 10,
                                "signal_changes": 2,
                                "green_lane": "north",
                                "phase": "EMERGENCY",
                                "emergency": True,
                                "signal": {
                                    "north": {"state": "GREEN", "remaining": 20, "demand": 3},
                                    "south": {"state": "RED", "remaining": 20, "demand": 1},
                                },
                                "lane_counts": {"north": 3, "south": 1},
                                "density_levels": {"north": {"level": "LIGHT"}, "south": {"level": "CLEAR"}},
                                "db": {"violations": 0},
                            }
                        ),
                    ),
                )
                viewer_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                viewer_page.fill('input[name="username"]', "viewer_pw")
                viewer_page.fill('input[name="password"]', "ViewerPass!123")
                viewer_page.click('button[type="submit"]')
                viewer_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                viewer_page.wait_for_selector("#signal-grid .signal-card")

                viewer_checks = viewer_page.evaluate(
                    """() => ({
                        canOperate: window.Traffic.capabilities.canOperate,
                        canAdmin: window.Traffic.capabilities.canAdmin,
                        overrideCount: document.querySelectorAll('.override').length,
                        clear1: document.getElementById('clear-emergency') !== null,
                        clear2: document.getElementById('clear-emergency-2') !== null,
                        bannerVisible: !document.getElementById('emergency-banner').classList.contains('hidden'),
                    })"""
                )
                assert viewer_checks == {
                    "canOperate": False,
                    "canAdmin": False,
                    "overrideCount": 0,
                    "clear1": False,
                    "clear2": False,
                    "bannerVisible": True,
                }
                viewer_ctx.close()

                # 2. Operator failed override & clearEmergency display persistent toasts while #status-text stays live
                op_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                op_page = op_ctx.new_page()

                stats_polls = {"count": 0}

                def _mock_stats(route):
                    stats_polls["count"] += 1
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "worker": {"running": True, "source": "demo"},
                                "detector": {"name": "yolo11n", "device": "cpu"},
                                "updated_at": "2026-12-24T12:00:00Z",
                                "fps": 12.0,
                                "vehicles_current_frame": 4,
                                "vehicles_total": 10,
                                "signal_changes": 2,
                                "green_lane": "north",
                                "phase": "GREEN",
                                "emergency": False,
                                "signal": {
                                    "north": {"state": "GREEN", "remaining": 20, "demand": 3},
                                    "south": {"state": "RED", "remaining": 20, "demand": 1},
                                },
                                "lane_counts": {"north": 3, "south": 1},
                                "density_levels": {"north": {"level": "LIGHT"}, "south": {"level": "CLEAR"}},
                                "db": {"violations": 0},
                            }
                        ),
                    )

                op_page.route("**/api/stats*", _mock_stats)
                op_page.route(
                    "**/api/override",
                    lambda route: route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"error": "signal controller busy"}),
                    ),
                )
                op_page.route(
                    "**/api/override/clear",
                    lambda route: route.fulfill(
                        status=503,
                        content_type="application/json",
                        body=json.dumps({"error": "override clear unavailable"}),
                    ),
                )

                op_page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                op_page.fill('input[name="username"]', "operator_pw")
                op_page.fill('input[name="password"]', "OperatorPass!123")
                op_page.click('button[type="submit"]')
                op_page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                op_page.wait_for_function("() => document.getElementById('status-text').textContent === 'live'")

                layout_before = op_page.evaluate(
                    "() => { const r = document.getElementById('main-content').getBoundingClientRect(); return {top: r.top, left: r.left, width: r.width}; }"
                )

                # Trigger override() failure
                op_page.focus("#signal-grid .override")
                op_page.click("#signal-grid .override")
                op_page.wait_for_selector("#toast-region .toast.alert-error")

                # Trigger clearEmergency() failure
                op_page.focus("#clear-emergency-2")
                op_page.click("#clear-emergency-2")
                op_page.wait_for_function("() => document.querySelectorAll('#toast-region .toast.alert-error').length === 2")

                # Wait across at least two 1-second poll cycles and confirm toasts persist and #status-text stays "live"
                polls_before_wait = stats_polls["count"]
                op_page.wait_for_function(
                    "() => document.getElementById('status-text').textContent === 'live'",
                    timeout=5000,
                )
                op_page.wait_for_timeout(2300)
                assert stats_polls["count"] >= polls_before_wait + 2

                toast_state = op_page.evaluate(
                    """() => {
                        const toasts = Array.from(document.querySelectorAll('#toast-region .toast')).map(t => ({
                            cls: t.className,
                            role: t.getAttribute('role'),
                            text: t.querySelector('.toast-message').textContent,
                        }));
                        const regionRect = document.getElementById('toast-region').getBoundingClientRect();
                        const topbarRect = document.querySelector('.topbar').getBoundingClientRect();
                        const videoRect = document.getElementById('live-feed').getBoundingClientRect();
                        const mainRect = document.getElementById('main-content').getBoundingClientRect();
                        return {
                            statusText: document.getElementById('status-text').textContent,
                            assertiveLive: document.getElementById('live-region-assertive').textContent,
                            toasts,
                            overlapsTopbar: regionRect.top < topbarRect.bottom && regionRect.bottom > topbarRect.top,
                            overlapsVideo: !(regionRect.right <= videoRect.left || regionRect.left >= videoRect.right || regionRect.bottom <= videoRect.top || regionRect.top >= videoRect.bottom),
                            mainRect: {top: mainRect.top, left: mainRect.left, width: mainRect.width},
                        };
                    }"""
                )
                assert toast_state["statusText"] == "live"
                assert "Clear failed: override clear unavailable" in toast_state["assertiveLive"]
                assert len(toast_state["toasts"]) == 2
                assert "Override failed: signal controller busy" in toast_state["toasts"][0]["text"]
                assert "Clear failed: override clear unavailable" in toast_state["toasts"][1]["text"]
                assert all(t["role"] == "alert" for t in toast_state["toasts"])
                assert not toast_state["overlapsTopbar"]
                assert not toast_state["overlapsVideo"]
                assert toast_state["mainRect"] == layout_before

                # Focus close button on the second toast and press Escape to dismiss it; focus moves to first toast's close button
                op_page.locator("#toast-region .toast .toast-close").nth(1).focus()
                op_page.keyboard.press("Escape")
                op_page.wait_for_function("() => document.querySelectorAll('#toast-region .toast').length === 1")
                focused_after_first = op_page.evaluate(
                    "() => document.activeElement && document.activeElement.classList.contains('toast-close')"
                )
                assert focused_after_first is True

                # Click remaining close button to dismiss; focus returns predictably to trigger element (or main) without shifting layout
                op_page.locator("#toast-region .toast .toast-close").first.click()
                op_page.wait_for_function("() => document.querySelectorAll('#toast-region .toast').length === 0")
                after_dismiss = op_page.evaluate(
                    """() => {
                        const r = document.getElementById('main-content').getBoundingClientRect();
                        return {
                            activeTag: document.activeElement ? document.activeElement.tagName : null,
                            activeClass: document.activeElement ? document.activeElement.className : '',
                            activeId: document.activeElement ? document.activeElement.id : '',
                            mainRect: {top: r.top, left: r.left, width: r.width},
                        };
                    }"""
                )
                assert after_dismiss["mainRect"] == layout_before
                assert (
                    "override" in after_dismiss["activeClass"]
                    or after_dismiss["activeId"] in ("clear-emergency-2", "main-content")
                )

                # 3. Verify mobile viewport (320x800) toast does not cause horizontal overflow or overlap topbar
                op_page.set_viewport_size({"width": 320, "height": 800})
                op_page.evaluate("() => window.Traffic.notify('Mobile error check', 'error', { persistent: true })")
                op_page.wait_for_selector("#toast-region .toast")
                mobile_metrics = op_page.evaluate(
                    """() => {
                        const sw = document.documentElement.scrollWidth;
                        const cw = document.documentElement.clientWidth;
                        const toastRect = document.querySelector('#toast-region .toast').getBoundingClientRect();
                        const topbarRect = document.querySelector('.topbar').getBoundingClientRect();
                        return {
                            sw,
                            cw,
                            toastLeft: toastRect.left,
                            toastRight: toastRect.right,
                            overlapsTopbar: toastRect.top < topbarRect.bottom && toastRect.bottom > topbarRect.top,
                        };
                    }"""
                )
                assert mobile_metrics["sw"] <= mobile_metrics["cw"]
                assert mobile_metrics["toastLeft"] >= 0
                assert mobile_metrics["toastRight"] <= mobile_metrics["cw"] + 1
                assert not mobile_metrics["overlapsTopbar"]

                op_ctx.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
