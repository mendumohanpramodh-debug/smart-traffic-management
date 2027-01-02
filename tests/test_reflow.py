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

                # Sign in as admin to exercise all 7 panels on / including .panel-alerts and .panel-audit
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
                            tableWraps,
                            densityRows,
                            topbarRight: topbar.right,
                            statusbarRight: statusbar.right,
                            accountPasswordInputs: document.querySelectorAll(
                                'input[name="current_password"], input[name="new_password"], input[name="confirm_password"]'
                            ).length,
                            hasAccountPanel: Boolean(document.querySelector('#account')),
                        };
                    }"""
                )

                assert home_metrics["docSw"] <= home_metrics["docCw"], (
                    f"/ overflowed at 320px: scrollWidth={home_metrics['docSw']} > clientWidth={home_metrics['docCw']}"
                )
                assert home_metrics["topbarRight"] <= home_metrics["docCw"] + 1
                assert home_metrics["statusbarRight"] <= home_metrics["docCw"] + 1
                assert home_metrics["accountPasswordInputs"] == 0
                assert home_metrics["hasAccountPanel"] is False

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
                account_metrics = page.evaluate(
                    """() => {
                        const panel = document.querySelector('#account');
                        const rect = panel ? panel.getBoundingClientRect() : null;
                        return {
                            sw: document.documentElement.scrollWidth,
                            cw: document.documentElement.clientWidth,
                            hasAccount: Boolean(panel),
                            panelWidth: rect ? rect.width : 0,
                            panelRight: rect ? rect.right : 0,
                            passwordInputs: document.querySelectorAll('input[type="password"]').length,
                        };
                    }"""
                )
                assert account_metrics["hasAccount"] is True
                assert account_metrics["passwordInputs"] == 3
                assert account_metrics["sw"] <= account_metrics["cw"], (
                    f"/account overflowed at 320px: {account_metrics}"
                )
                assert account_metrics["panelWidth"] <= account_metrics["cw"]
                assert account_metrics["panelRight"] <= account_metrics["cw"] + 1
            finally:
                browser.close()
    finally:
        server.shutdown()


def test_desktop_top_row_balance_and_signal_strip_breakpoints(app):
    """Verify balanced top row at 1280x800, readable density tracks at 1051px, and signal strip breakpoints."""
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
                page.wait_for_selector("#signal-grid .signal-card")
                page.wait_for_selector("#density-bars .density-row")

                desktop = page.evaluate(
                    """() => {
                        const grid = document.querySelector('.grid').getBoundingClientRect();
                        const live = document.querySelector('.panel-live').getBoundingClientRect();
                        const sidebar = document.querySelector('.sidebar-stack').getBoundingClientRect();
                        const kpis = document.querySelector('.panel-kpis').getBoundingClientRect();
                        const density = document.querySelector('.panel-density').getBoundingClientRect();
                        const signals = document.querySelector('.panel-signals').getBoundingClientRect();
                        const cards = Array.from(document.querySelectorAll('#signal-grid .signal-card')).map(el => {
                            const r = el.getBoundingClientRect();
                            return { top: Math.round(r.top), left: Math.round(r.left), width: Math.round(r.width) };
                        });
                        const tracks = Array.from(document.querySelectorAll('.density-track')).map(
                            el => el.getBoundingClientRect().width
                        );
                        return {
                            gridWidth: grid.width,
                            live: { top: live.top, bottom: live.bottom, height: live.height, right: live.right },
                            sidebar: { top: sidebar.top, bottom: sidebar.bottom, height: sidebar.height, left: sidebar.left },
                            kpisBottom: kpis.bottom,
                            densityTop: density.top,
                            signals: { top: signals.top, width: signals.width },
                            cards,
                            minTrackWidth: Math.min(...tracks),
                            accountPasswordInputs: document.querySelectorAll(
                                'input[name="current_password"], input[name="new_password"], input[name="confirm_password"]'
                            ).length,
                        };
                    }"""
                )

                assert desktop["accountPasswordInputs"] == 0
                assert abs(desktop["live"]["top"] - desktop["sidebar"]["top"]) <= 2
                assert desktop["sidebar"]["left"] >= desktop["live"]["right"]
                assert desktop["densityTop"] > desktop["kpisBottom"]
                assert abs(desktop["live"]["height"] - desktop["sidebar"]["height"]) < 80, (
                    f"Top row columns unbalanced: live={desktop['live']}, sidebar={desktop['sidebar']}"
                )
                assert desktop["signals"]["width"] >= desktop["gridWidth"] - 2
                assert len(desktop["cards"]) == 4
                assert len({c["top"] for c in desktop["cards"]}) == 1, (
                    f"Expected 4 signal cards in one horizontal row at 1280px: {desktop['cards']}"
                )
                assert desktop["minTrackWidth"] >= 100

                # Narrowest desktop viewport before breakpoint: 1051px
                page.set_viewport_size({"width": 1051, "height": 800})
                narrow_desktop = page.evaluate(
                    """() => Array.from(document.querySelectorAll('.density-row')).map(row => ({
                        rowScrollWidth: row.scrollWidth,
                        rowClientWidth: row.clientWidth,
                        trackWidth: row.querySelector('.density-track').getBoundingClientRect().width,
                    }))"""
                )
                for row in narrow_desktop:
                    assert row["trackWidth"] >= 80, f"Density track too narrow at 1051px: {row}"
                    assert row["rowScrollWidth"] <= row["rowClientWidth"] + 1

                # Tablet breakpoint: 1050px -> 2 columns for .signal-grid
                page.set_viewport_size({"width": 1050, "height": 800})
                tablet_tops = page.evaluate(
                    """() => Array.from(document.querySelectorAll('#signal-grid .signal-card')).map(
                        el => Math.round(el.getBoundingClientRect().top)
                    )"""
                )
                assert len(set(tablet_tops)) == 2, f"Expected 2x2 signal cards at 1050px: {tablet_tops}"

                # Mobile breakpoint: 640px -> 1 column for .signal-grid
                page.set_viewport_size({"width": 640, "height": 800})
                mobile_tops = page.evaluate(
                    """() => Array.from(document.querySelectorAll('#signal-grid .signal-card')).map(
                        el => Math.round(el.getBoundingClientRect().top)
                    )"""
                )
                assert len(set(mobile_tops)) == 4, f"Expected 1-column signal cards at 640px: {mobile_tops}"
            finally:
                browser.close()
    finally:
        server.shutdown()
