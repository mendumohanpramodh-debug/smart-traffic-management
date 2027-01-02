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
    """Verify /login, /, /upload, and /account reflow cleanly at 320x800 without horizontal page scroll."""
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

                # Sign in as admin to exercise all 7 live dashboard panels including .panel-alerts and .panel-audit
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

                # 3. /upload at 320x800
                page.goto(f"{base_url}/upload", wait_until="domcontentloaded")
                upload_dims = page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
                )
                assert upload_dims["sw"] <= upload_dims["cw"], f"/upload overflowed at 320px: {upload_dims}"

                # 4. /account at 320x800
                page.goto(f"{base_url}/account", wait_until="domcontentloaded")
                account_dims = page.evaluate(
                    """() => {
                        const panel = document.querySelector('#account').getBoundingClientRect();
                        return {
                            sw: document.documentElement.scrollWidth,
                            cw: document.documentElement.clientWidth,
                            panelRight: panel.right,
                            panelWidth: panel.width,
                        };
                    }"""
                )
                assert account_dims["sw"] <= account_dims["cw"], f"/account overflowed at 320px: {account_dims}"
                assert account_dims["panelRight"] <= account_dims["cw"] + 1, f"#account overflowed right edge: {account_dims}"

                # 5. Desktop 1280x800 layout check on /
                desktop_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                desktop = desktop_ctx.new_page()
                desktop.goto(f"{base_url}/login", wait_until="domcontentloaded")
                desktop.fill('input[name="username"]', "admin")
                desktop.fill('input[name="password"]', "ChangeMe!123")
                desktop.click('button[type="submit"]')
                desktop.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                desktop.wait_for_selector("#density-bars .density-row")

                desktop_layout = desktop.evaluate(
                    """() => {
                        const rect = sel => {
                            const r = document.querySelector(sel).getBoundingClientRect();
                            return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width };
                        };
                        return {
                            live: rect('.panel-live'),
                            density: rect('.panel-density'),
                            kpis: rect('.panel-kpis'),
                            signals: rect('.panel-signals'),
                            violations: rect('.panel-violations'),
                            hasAccount: Boolean(document.querySelector('#account')),
                            hasAccountPasswordForm: Boolean(document.querySelector('form[action="/account/password"]')),
                        };
                    }"""
                )

                assert not desktop_layout["hasAccount"], "#account must not render on /"
                assert not desktop_layout["hasAccountPasswordForm"], (
                    "Account password-change form must not render on /"
                )
                assert abs(desktop_layout["density"]["left"] - desktop_layout["live"]["left"]) <= 1
                assert abs(desktop_layout["density"]["width"] - desktop_layout["live"]["width"]) <= 1
                gap_left = desktop_layout["density"]["top"] - desktop_layout["live"]["bottom"]
                assert abs(gap_left - 18) <= 1, f"Expected 18px gap below .panel-live, got {gap_left}px"
                gap_right = desktop_layout["signals"]["top"] - desktop_layout["kpis"]["bottom"]
                assert abs(gap_right - 18) <= 1, f"Expected 18px gap below .panel-kpis, got {gap_right}px"
                assert desktop_layout["kpis"]["left"] > desktop_layout["live"]["right"]
                assert desktop_layout["violations"]["top"] >= max(
                    desktop_layout["density"]["bottom"], desktop_layout["signals"]["bottom"]
                )
                desktop_ctx.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
