"""Focus-not-obscured regression tests for WCAG 2.2 SC 2.4.11 (sticky .topbar)."""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = ROOT / "dashboard" / "static" / "css" / "style.css"


def test_css_defines_responsive_topbar_scroll_padding():
    """Verify style.css defines --topbar-offset, html scroll-padding-top, and .skip-link z-index."""
    css = STYLE_CSS.read_text(encoding="utf-8")

    root_match = re.search(r"(?m)^:root\s*\{([^}]*)\}", css)
    assert root_match is not None, ":root rule not found in style.css"
    assert re.search(r"--topbar-offset\s*:\s*76px\b", root_match.group(1)), (
        ":root must define --topbar-offset: 76px"
    )

    html_match = re.search(r"(?m)^html\s*\{([^}]*)\}", css)
    assert html_match is not None, "html rule not found in style.css"
    assert re.search(r"scroll-padding-top\s*:\s*var\(--topbar-offset\)", html_match.group(1)), (
        "html must set scroll-padding-top: var(--topbar-offset)"
    )

    media_match = re.search(r"@media\s*\(\s*max-width\s*:\s*640px\s*\)\s*\{([\s\S]*?)\n\}", css)
    assert media_match is not None, "@media (max-width: 640px) block not found in style.css"
    assert re.search(r"--topbar-offset\s*:\s*144px\b", media_match.group(1)), (
        "@media (max-width: 640px) must override --topbar-offset: 144px"
    )

    skip_link_match = re.search(r"(?m)^\.skip-link\s*\{([^}]*)\}", css)
    assert skip_link_match is not None, ".skip-link rule not found in style.css"
    assert re.search(r"\bz-index\s*:\s*100\b", skip_link_match.group(1)), (
        ".skip-link must keep z-index: 100 so it renders above .topbar"
    )


def _get_active_focus_metrics(page) -> dict[str, object]:
    return page.evaluate(
        """() => {
            const el = document.activeElement;
            const topbar = document.querySelector('.topbar').getBoundingClientRect();
            if (!el || el === document.body || el === document.documentElement) {
                return { tag: null, inMain: false, topbarBottom: topbar.bottom };
            }
            const inMain = Boolean(el.closest('#main-content'));
            const rect = el.getBoundingClientRect();
            const dropzone = el.closest('.dropzone');
            const dropzoneRect = dropzone ? dropzone.getBoundingClientRect() : null;
            return {
                tag: el.tagName.toLowerCase(),
                id: el.id || '',
                name: el.getAttribute('name') || '',
                cls: el.className || '',
                inMain,
                topbarBottom: topbar.bottom,
                top: rect.top,
                bottom: rect.bottom,
                dropzoneTop: dropzoneRect ? dropzoneRect.top : null,
                dropzoneBottom: dropzoneRect ? dropzoneRect.bottom : null,
            };
        }"""
    )


def _describe_element(info: dict[str, object]) -> str:
    tag = info.get("tag") or "unknown"
    el_id = f"#{info['id']}" if info.get("id") else ""
    name = f"[name='{info['name']}']" if info.get("name") else ""
    cls = f".{str(info['cls']).replace(' ', '.')}" if info.get("cls") else ""
    return f"{tag}{el_id}{name}{cls}"


def test_focus_not_obscured_by_sticky_topbar(app):
    """Verify Tab, Shift+Tab, and #audit anchor scrolling keep focused controls below .topbar."""
    sync_api = pytest.importorskip("playwright.sync_api")

    db = app.extensions["traffic"]["system"].db
    db.log_violation(
        "RED_LIGHT",
        lane_id="north",
        vehicle_class="car",
        confidence=0.91,
        bbox=[100, 100, 200, 200],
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
            except (sync_api.Error, OSError) as exc:  # pragma: no cover - skip when browser binary is unavailable
                pytest.skip(f"Playwright Chromium browser unavailable: {exc}")

            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page.route("**/stream", lambda route: route.abort())

                # Sign in as admin to render all dashboard panels including #violations and #audit
                page.goto(f"{base_url}/login", wait_until="load")
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")
                page.wait_for_selector("#signal-grid button.override")
                page.wait_for_function(
                    "() => !document.querySelector('#audit-body').textContent.includes('Loading')"
                )

                # 1. Verify computed scrollPaddingTop across breakpoints
                for width, height, expected in (
                    (1280, 800, "76px"),
                    (1280, 600, "76px"),
                    (641, 640, "76px"),
                    (640, 640, "144px"),
                    (320, 640, "144px"),
                    (320, 568, "144px"),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    computed = page.evaluate(
                        "() => getComputedStyle(document.documentElement).scrollPaddingTop"
                    )
                    assert computed == expected, (
                        f"Expected scrollPaddingTop={expected} at {width}x{height}, got {computed}"
                    )

                # 2. Verify forward Tab and reverse Shift+Tab on / across all required viewports
                for width, height in ((1280, 800), (1280, 600), (320, 640), (320, 568)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("() => window.scrollTo(0, 0)")

                    # Forward Tab from top of page through main-content controls
                    page.locator(".skip-link").focus()
                    forward_seen: set[str] = set()
                    for _ in range(30):
                        page.keyboard.press("Tab")
                        info = _get_active_focus_metrics(page)
                        if info["inMain"]:
                            desc = _describe_element(info)
                            forward_seen.add(desc)
                            assert float(info["top"]) >= float(info["topbarBottom"]) - 0.5, (
                                f"Forward Tab obscured {desc} on / at {width}x{height}: "
                                f"top={info['top']} < topbarBottom={info['topbarBottom']}"
                            )
                        if info.get("tag") == "button" and info.get("inMain") and "btn-primary" in str(info.get("cls")):
                            break

                    assert forward_seen, f"No main-content controls focused during forward Tab at {width}x{height}"

                    # Reverse Shift+Tab from bottom of main content (#violations filter reset) back to topbar
                    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    page.locator("#filter-reset").focus()

                    seen_ids: set[str] = set()
                    seen_override_count = 0

                    for _ in range(40):
                        page.keyboard.press("Shift+Tab")
                        info = _get_active_focus_metrics(page)
                        if not info["inMain"]:
                            break

                        desc = _describe_element(info)
                        assert float(info["top"]) >= float(info["topbarBottom"]) - 0.5, (
                            f"Shift+Tab obscured {desc} on / at {width}x{height}: "
                            f"top={info['top']} < topbarBottom={info['topbarBottom']}"
                        )
                        if info.get("id"):
                            seen_ids.add(str(info["id"]))
                        if "override" in str(info.get("cls")).split():
                            seen_override_count += 1

                    assert "clear-emergency-2" in seen_ids, (
                        f"#clear-emergency-2 was not reached via Shift+Tab at {width}x{height}"
                    )
                    assert {"filter-status", "filter-lane", "filter-type"} <= seen_ids, (
                        f"#violations filter controls were not all reached via Shift+Tab at {width}x{height}: {seen_ids}"
                    )
                    assert seen_override_count == 4, (
                        f"Expected 4 button.override controls via Shift+Tab at {width}x{height}, saw {seen_override_count}"
                    )

                # 3. Verify #audit fragment navigation clears sticky .topbar
                for width, height in ((1280, 600), (320, 640)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("() => window.scrollTo(0, 0)")
                    page.locator('.topnav a[href$="#audit"]').click()
                    audit_metrics = page.evaluate(
                        """() => {
                            const topbar = document.querySelector('.topbar').getBoundingClientRect();
                            const audit = document.querySelector('#audit').getBoundingClientRect();
                            const heading = document.querySelector('#audit h2').getBoundingClientRect();
                            return {
                                topbarBottom: topbar.bottom,
                                auditTop: audit.top,
                                headingTop: heading.top,
                            };
                        }"""
                    )
                    assert audit_metrics["auditTop"] >= audit_metrics["topbarBottom"] - 0.5, (
                        f"#audit panel obscured by .topbar at {width}x{height}: {audit_metrics}"
                    )
                    assert audit_metrics["headingTop"] >= audit_metrics["topbarBottom"] - 0.5, (
                        f"#audit heading obscured by .topbar at {width}x{height}: {audit_metrics}"
                    )

                # 4. Verify /upload with #result-panel visible at 1280x600 and 320x640
                page.goto(f"{base_url}/upload", wait_until="load")
                page.evaluate(
                    """() => {
                        const panel = document.getElementById('result-panel');
                        panel.classList.remove('hidden');
                        document.getElementById('result-link').setAttribute('href', '/uploads/sample.mp4');
                    }"""
                )

                for width, height in ((1280, 600), (320, 640)):
                    page.set_viewport_size({"width": width, "height": height})

                    # Forward Tab from top to #result-link
                    page.evaluate("() => window.scrollTo(0, 0)")
                    page.locator(".skip-link").focus()
                    for _ in range(20):
                        page.keyboard.press("Tab")
                        info = _get_active_focus_metrics(page)
                        if info["inMain"]:
                            desc = _describe_element(info)
                            assert float(info["top"]) >= float(info["topbarBottom"]) - 0.5, (
                                f"Forward Tab obscured {desc} on /upload at {width}x{height}: "
                                f"top={info['top']} < topbarBottom={info['topbarBottom']}"
                            )
                            if info["dropzoneTop"] is not None:
                                assert float(info["dropzoneTop"]) >= float(info["topbarBottom"]) - 0.5, (
                                    f"Forward Tab obscured #dropzone on /upload at {width}x{height}: {info}"
                                )
                        if info.get("id") == "result-link":
                            break

                    # Reverse Shift+Tab from #result-link back through #upload-button and #dropzone
                    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    page.locator("#result-link").focus()

                    upload_seen: set[str] = set()
                    for _ in range(10):
                        page.keyboard.press("Shift+Tab")
                        info = _get_active_focus_metrics(page)
                        if not info["inMain"]:
                            break
                        desc = _describe_element(info)
                        assert float(info["top"]) >= float(info["topbarBottom"]) - 0.5, (
                            f"Shift+Tab obscured {desc} on /upload at {width}x{height}: "
                            f"top={info['top']} < topbarBottom={info['topbarBottom']}"
                        )
                        if info["dropzoneTop"] is not None:
                            assert float(info["dropzoneTop"]) >= float(info["topbarBottom"]) - 0.5, (
                                f"Shift+Tab obscured #dropzone on /upload at {width}x{height}: {info}"
                            )
                        if info.get("id"):
                            upload_seen.add(str(info["id"]))

                    assert {"upload-button", "video-input"} <= upload_seen, (
                        f"Expected #upload-button and #video-input during Shift+Tab on /upload "
                        f"at {width}x{height}, saw {upload_seen}"
                    )

                # 5. Verify /account forward Tab and reverse Shift+Tab at 1280x600 and 320x640
                page.goto(f"{base_url}/account", wait_until="load")
                for width, height in ((1280, 600), (320, 640)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    page.locator('#account button[type="submit"]').focus()

                    account_seen_names: set[str] = set()
                    for _ in range(15):
                        page.keyboard.press("Shift+Tab")
                        info = _get_active_focus_metrics(page)
                        if not info["inMain"]:
                            break
                        desc = _describe_element(info)
                        assert float(info["top"]) >= float(info["topbarBottom"]) - 0.5, (
                            f"Shift+Tab obscured {desc} on /account at {width}x{height}: "
                            f"top={info['top']} < topbarBottom={info['topbarBottom']}"
                        )
                        if info.get("name"):
                            account_seen_names.add(str(info["name"]))

                    assert {"current_password", "new_password", "confirm_password"} <= account_seen_names, (
                        f"#account password inputs were not all reached via Shift+Tab on /account "
                        f"at {width}x{height}: {account_seen_names}"
                    )
            finally:
                browser.close()
    finally:
        server.shutdown()
