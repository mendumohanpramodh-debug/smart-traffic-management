"""Reflow regression tests for WCAG 2.2 SC 1.4.10 (320 CSS pixels)."""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = ROOT / "dashboard" / "static" / "css" / "style.css"


def test_panel_css_allows_grid_shrinking():
    """Ensure .panel opts out of CSS Grid min-width: auto so tables scroll inside .table-wrap."""
    css = STYLE_CSS.read_text(encoding="utf-8")

    panel_match = re.search(r"(?m)^\.panel\s*\{([^}]*)\}", css)
    assert panel_match is not None, ".panel rule not found in style.css"
    assert re.search(r"\bmin-width\s*:\s*0\b", panel_match.group(1)), (
        ".panel must set min-width: 0 so CSS Grid items shrink to fit 1fr at 320px"
    )

    table_wrap_match = re.search(r"(?m)^\.table-wrap\s*\{([^}]*)\}", css)
    assert table_wrap_match is not None, ".table-wrap rule not found in style.css"
    assert re.search(r"\boverflow-x\s*:\s*auto\b", table_wrap_match.group(1)), (
        ".table-wrap must keep overflow-x: auto for horizontal table scrolling"
    )


def test_dashboard_reflow_at_320px(app):
    """Verify /, /upload, and /login reflow cleanly at 320x800 without horizontal page scroll."""
    sync_api = pytest.importorskip("playwright.sync_api")

    db = app.extensions["traffic"]["system"].db
    db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.91,
        bbox=[100, 100, 200, 200],
    )
    db.log_violation(
        "FOOTPATH",
        lane_id="south",
        vehicle_class="motorcycle",
        confidence=0.87,
        bbox=[50, 50, 120, 140],
    )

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
                context = browser.new_context(viewport={"width": 320, "height": 800})
                page = context.new_page()

                # 1. /login at 320x800
                page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                login_dims = page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
                )
                assert login_dims["sw"] <= login_dims["cw"], f"/login overflowed at 320px: {login_dims}"

                # Sign in as admin to exercise all 6 monitoring panels including .panel-audit
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                page.wait_for_selector("#density-bars .density-row")
                page.wait_for_function(
                    "() => !document.querySelector('#audit-body').textContent.includes('Loading')"
                )
                page.wait_for_function(
                    "() => !document.querySelector('#violations-body').textContent.includes('No violations')"
                )

                # 2. / at 320x800
                home_metrics = page.evaluate(
                    """() => {
                        const docSw = document.documentElement.scrollWidth;
                        const docCw = document.documentElement.clientWidth;
                        const panels = Array.from(document.querySelectorAll('.panel')).map(el => ({
                            cls: el.className,
                            width: el.getBoundingClientRect().width,
                            right: el.getBoundingClientRect().right,
                        }));
                        const tableWraps = ['.panel-violations', '.panel-audit'].map(sel => {
                            const panel = document.querySelector(sel);
                            const wrap = panel.querySelector('.table-wrap');
                            return {
                                sel,
                                panelWidth: panel.getBoundingClientRect().width,
                                wrapWidth: wrap.getBoundingClientRect().width,
                                wrapScrollWidth: wrap.scrollWidth,
                                wrapClientWidth: wrap.clientWidth,
                            };
                        });
                        const densityRows = Array.from(document.querySelectorAll('.density-row')).map(row => ({
                            rowWidth: row.getBoundingClientRect().width,
                            rowScrollWidth: row.scrollWidth,
                            rowClientWidth: row.clientWidth,
                            trackWidth: row.querySelector('.density-track').getBoundingClientRect().width,
                        }));
                        const topbar = document.querySelector('.topbar').getBoundingClientRect();
                        const statusbar = document.querySelector('.statusbar').getBoundingClientRect();
                        return {
                            docSw,
                            docCw,
                            panels,
                            hasAccountPanel: Boolean(document.querySelector('.grid .panel-account')),
                            tableWraps,
                            densityRows,
                            topbarRight: topbar.right,
                            statusbarRight: statusbar.right,
                        };
                    }"""
                )

                assert home_metrics["docSw"] <= home_metrics["docCw"], (
                    f"/ overflowed at 320px: scrollWidth={home_metrics['docSw']} > clientWidth={home_metrics['docCw']}"
                )
                assert home_metrics["topbarRight"] <= home_metrics["docCw"] + 1
                assert home_metrics["statusbarRight"] <= home_metrics["docCw"] + 1
                assert not home_metrics["hasAccountPanel"], "Expected no .panel-account inside .grid"

                assert len(home_metrics["panels"]) == 7
                for panel in home_metrics["panels"]:
                    assert panel["width"] <= home_metrics["docCw"], f"Panel widened past viewport: {panel}"
                    assert panel["right"] <= home_metrics["docCw"] + 1, f"Panel overflows right edge: {panel}"

                for wrap in home_metrics["tableWraps"]:
                    assert wrap["panelWidth"] <= home_metrics["docCw"], f"Table widened parent panel: {wrap}"
                    assert wrap["wrapWidth"] <= wrap["panelWidth"], f".table-wrap wider than .panel: {wrap}"
                    assert wrap["wrapScrollWidth"] > wrap["wrapClientWidth"], (
                        f"Expected {wrap['sel']} .table-wrap to contain horizontal table overflow: {wrap}"
                    )

                assert home_metrics["densityRows"], "Expected density rows to be rendered"
                for row in home_metrics["densityRows"]:
                    assert row["trackWidth"] > 0, f"Density bar track collapsed: {row}"
                    assert row["rowScrollWidth"] <= row["rowClientWidth"] + 1, f"Density row overflowed: {row}"

                # Verify sequential keyboard Tab reaches both .table-wrap regions and ArrowRight scrolls them
                reached_wraps: dict[str, dict[str, int | str | None]] = {}
                target_selectors = [".panel-violations .table-wrap", ".panel-audit .table-wrap"]
                for _ in range(80):
                    page.keyboard.press("Tab")
                    active_match = page.evaluate(
                        """(selectors) => {
                            const el = document.activeElement;
                            if (!el) return null;
                            for (const sel of selectors) {
                                if (el.matches(sel)) {
                                    return {
                                        sel,
                                        role: el.getAttribute('role'),
                                        tabindex: el.getAttribute('tabindex'),
                                        labelledBy: el.getAttribute('aria-labelledby'),
                                        scrollLeftBefore: el.scrollLeft,
                                    };
                                }
                            }
                            return null;
                        }""",
                        target_selectors,
                    )
                    if active_match and active_match["sel"] not in reached_wraps:
                        page.keyboard.press("ArrowRight")
                        try:
                            page.wait_for_function(
                                "() => document.activeElement && document.activeElement.scrollLeft > 0",
                                timeout=2000,
                            )
                        except sync_api.TimeoutError:
                            pass
                        scroll_after = page.evaluate("() => document.activeElement.scrollLeft")
                        active_match["scrollLeftAfter"] = scroll_after
                        reached_wraps[active_match["sel"]] = active_match
                        if len(reached_wraps) == len(target_selectors):
                            break

                for sel in target_selectors:
                    assert sel in reached_wraps, f"Keyboard Tab did not reach {sel}; reached={list(reached_wraps)}"
                    info = reached_wraps[sel]
                    assert info["role"] == "region", f"Unexpected role for {sel}: {info}"
                    assert info["tabindex"] == "0", f"Unexpected tabindex for {sel}: {info}"
                    assert info["scrollLeftAfter"] > info["scrollLeftBefore"], (
                        f"Expected ArrowRight to horizontally scroll {sel}: {info}"
                    )

                # 2b. / with password dialog open at 320x800
                page.click("#password-dialog-trigger")
                home_dialog = page.evaluate(
                    """() => {
                        const dlg = document.getElementById('password-dialog');
                        const rect = dlg.getBoundingClientRect();
                        return {
                            open: dlg.open,
                            docSw: document.documentElement.scrollWidth,
                            docCw: document.documentElement.clientWidth,
                            dlgSw: dlg.scrollWidth,
                            dlgCw: dlg.clientWidth,
                            left: rect.left,
                            right: rect.right,
                            width: rect.width,
                        };
                    }"""
                )
                assert home_dialog["open"], "Expected password dialog to open on /"
                assert home_dialog["docSw"] <= home_dialog["docCw"], f"/ overflowed with dialog open: {home_dialog}"
                assert home_dialog["dlgSw"] <= home_dialog["dlgCw"] + 1, f"Dialog content overflowed horizontally: {home_dialog}"
                assert home_dialog["left"] >= 0 and home_dialog["right"] <= home_dialog["docCw"] + 1, (
                    f"Dialog exceeded 320px viewport: {home_dialog}"
                )
                page.keyboard.press("Escape")
                assert page.evaluate("() => !document.getElementById('password-dialog').open")

                # 3. /upload at 320x800 (closed and open dialog)
                page.goto(f"{base_url}/upload", wait_until="domcontentloaded")
                upload_dims = page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
                )
                assert upload_dims["sw"] <= upload_dims["cw"], f"/upload overflowed at 320px: {upload_dims}"

                page.click("#password-dialog-trigger")
                upload_dialog = page.evaluate(
                    """() => {
                        const dlg = document.getElementById('password-dialog');
                        const rect = dlg.getBoundingClientRect();
                        return {
                            open: dlg.open,
                            docSw: document.documentElement.scrollWidth,
                            docCw: document.documentElement.clientWidth,
                            left: rect.left,
                            right: rect.right,
                        };
                    }"""
                )
                assert upload_dialog["open"], "Expected password dialog to open on /upload"
                assert upload_dialog["docSw"] <= upload_dialog["docCw"], (
                    f"/upload overflowed with dialog open: {upload_dialog}"
                )
                assert upload_dialog["left"] >= 0 and upload_dialog["right"] <= upload_dialog["docCw"] + 1, (
                    f"Dialog exceeded 320px viewport on /upload: {upload_dialog}"
                )
            finally:
                browser.close()
    finally:
        server.shutdown()


def test_desktop_paired_layout_and_password_dialog(app):
    """Verify 1280x800 paired live/density layout and modal password dialog lifecycle."""
    sync_api = pytest.importorskip("playwright.sync_api")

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
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()

                page.goto(f"{base_url}/login", wait_until="domcontentloaded")
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                page.wait_for_selector("#density-bars .density-row")

                layout = page.evaluate(
                    """() => {
                        const live = document.querySelector('.panel-live').getBoundingClientRect();
                        const density = document.querySelector('.panel-density').getBoundingClientRect();
                        const kpis = document.querySelector('.panel-kpis').getBoundingClientRect();
                        const signals = document.querySelector('.panel-signals').getBoundingClientRect();
                        return {
                            liveBottom: live.bottom,
                            liveLeft: live.left,
                            liveWidth: live.width,
                            densityTop: density.top,
                            densityLeft: density.left,
                            densityWidth: density.width,
                            kpisBottom: kpis.bottom,
                            signalsTop: signals.top,
                            hasAccountPanel: Boolean(document.querySelector('.grid .panel-account')),
                        };
                    }"""
                )

                gap = layout["densityTop"] - layout["liveBottom"]
                assert 16 <= gap <= 20, f"Expected ~18px gap between .panel-live and .panel-density, got {gap}px: {layout}"
                assert abs(layout["densityLeft"] - layout["liveLeft"]) <= 1
                assert abs(layout["densityWidth"] - layout["liveWidth"]) <= 1
                assert 16 <= (layout["signalsTop"] - layout["kpisBottom"]) <= 20
                assert not layout["hasAccountPanel"]

                # Open dialog, verify focus inside dialog, close with Escape, verify focus restored
                page.click("#password-dialog-trigger")
                assert page.evaluate("() => document.getElementById('password-dialog').open")
                assert page.evaluate(
                    "() => document.getElementById('password-dialog').contains(document.activeElement)"
                )
                page.keyboard.press("Escape")
                assert page.evaluate("() => !document.getElementById('password-dialog').open")
                assert page.evaluate("() => document.activeElement && document.activeElement.id") == "password-dialog-trigger"

                # Open dialog, close with Cancel, verify focus restored
                page.click("#password-dialog-trigger")
                assert page.evaluate("() => document.getElementById('password-dialog').open")
                page.click("#password-dialog-cancel")
                assert page.evaluate("() => !document.getElementById('password-dialog').open")
                assert page.evaluate("() => document.activeElement && document.activeElement.id") == "password-dialog-trigger"

                # Submit wrong current password -> redirects with ?password=wrong, shows alert, reopens dialog
                page.click("#password-dialog-trigger")
                page.fill('#password-form input[name="current_password"]', "WrongPassword!123")
                page.fill('#password-form input[name="new_password"]', "BrandNewPass!456")
                page.fill('#password-form input[name="confirm_password"]', "BrandNewPass!456")
                page.click('#password-form button[type="submit"]')
                page.wait_for_url(f"{base_url}/?password=wrong", wait_until="domcontentloaded")
                assert page.evaluate("() => document.getElementById('password-dialog').open")
                alert_text = page.locator('#password-dialog [role="alert"]').text_content()
                assert "Current password is incorrect." in alert_text

                # Submit mismatched confirmation -> redirects with ?password=invalid, shows alert, reopens dialog
                page.fill('#password-form input[name="current_password"]', "ChangeMe!123")
                page.fill('#password-form input[name="new_password"]', "BrandNewPass!456")
                page.fill('#password-form input[name="confirm_password"]', "DifferentPass!789")
                page.click('#password-form button[type="submit"]')
                page.wait_for_url(f"{base_url}/?password=invalid", wait_until="domcontentloaded")
                assert page.evaluate("() => document.getElementById('password-dialog').open")
                invalid_text = page.locator('#password-dialog [role="alert"]').text_content()
                assert "New password must be at least 10 characters and match the confirmation." in invalid_text
            finally:
                browser.close()
    finally:
        server.shutdown()
