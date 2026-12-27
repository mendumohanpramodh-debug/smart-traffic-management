from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = ROOT / "dashboard" / "static" / "css" / "style.css"


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    hex_str = value.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(ch * 2 for ch in hex_str)
    return (int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16))


def _parse_rgb_func(value: str) -> tuple[int, int, int]:
    match = re.search(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", value)
    assert match is not None, f"Could not parse rgb color: {value!r}"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _channel(c: int) -> float:
        srgb = c / 255.0
        return srgb / 12.92 if srgb <= 0.04045 else ((srgb + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _contrast_ratio(rgb1: tuple[int, int, int], rgb2: tuple[int, int, int]) -> float:
    lum1 = _relative_luminance(rgb1)
    lum2 = _relative_luminance(rgb2)
    lighter = max(lum1, lum2)
    darker = min(lum1, lum2)
    return (lighter + 0.05) / (darker + 0.05)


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


def test_upload_progress_track_border_and_contrast_tokens():
    """Verify .progress declares a 1px var(--line) border meeting WCAG 2.2 SC 1.4.11 (>= 3:1)."""
    css = STYLE_CSS.read_text(encoding="utf-8")

    progress_match = re.search(r"(?m)^\.progress\s*\{([^}]*)\}", css)
    assert progress_match is not None, ".progress rule not found in style.css"
    progress_body = progress_match.group(1)
    assert re.search(r"\bborder\s*:\s*1px\s+solid\s+var\(--line\)", progress_body), (
        ".progress must declare border: 1px solid var(--line) to match .density-track"
    )

    bg_match = re.search(r"\bbackground\s*:\s*(#[0-9a-fA-F]{3,6})\b", progress_body)
    assert bg_match is not None, ".progress track background hex color not found"
    track_bg = _hex_to_rgb(bg_match.group(1))

    root_match = re.search(r"(?m)^:root\s*\{([^}]*)\}", css)
    assert root_match is not None, ":root block not found in style.css"
    root_body = root_match.group(1)

    tokens = {}
    for name in ("--line", "--panel", "--panel-2"):
        token_match = re.search(rf"{re.escape(name)}\s*:\s*(#[0-9a-fA-F]{{3,6}})\b", root_body)
        assert token_match is not None, f"{name} token not found in :root"
        tokens[name] = _hex_to_rgb(token_match.group(1))

    line_rgb = tokens["--line"]
    for label, surface_rgb in (
        ("--panel", tokens["--panel"]),
        ("--panel-2", tokens["--panel-2"]),
        (".progress background", track_bg),
    ):
        ratio = _contrast_ratio(line_rgb, surface_rgb)
        assert ratio >= 3.0, (
            f"--line contrast against {label} is {ratio:.2f}:1, expected >= 3.0:1 (WCAG 2.2 SC 1.4.11)"
        )


def test_upload_progress_track_rendered_border_contrast(app):
    """Verify rendered #progress-wrap on /upload has >= 1px border with >= 3:1 contrast against .panel."""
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
            except (sync_api.Error, OSError) as exc:  # pragma: no cover - skip when browser binary is unavailable
                pytest.skip(f"Playwright Chromium browser unavailable: {exc}")

            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page.route("**/stream", lambda route: route.abort())

                page.goto(f"{base_url}/login", wait_until="load")
                page.fill('input[name="username"]', "admin")
                page.fill('input[name="password"]', "ChangeMe!123")
                page.click('button[type="submit"]')
                page.wait_for_url(f"{base_url}/", wait_until="domcontentloaded")

                page.goto(f"{base_url}/upload", wait_until="load")
                metrics = page.evaluate(
                    """() => {
                        const wrap = document.getElementById('progress-wrap');
                        const bar = document.getElementById('progress-bar');
                        const panel = wrap.closest('.panel');
                        wrap.classList.remove('hidden');
                        bar.style.width = '38%';
                        const wrapStyle = window.getComputedStyle(wrap);
                        const panelStyle = window.getComputedStyle(panel);
                        return {
                            borderTopWidth: parseFloat(wrapStyle.borderTopWidth),
                            borderTopStyle: wrapStyle.borderTopStyle,
                            borderTopColor: wrapStyle.borderTopColor,
                            trackBgColor: wrapStyle.backgroundColor,
                            trackHeight: wrap.getBoundingClientRect().height,
                            barHeight: bar.getBoundingClientRect().height,
                            panelBgImage: panelStyle.backgroundImage,
                            panelBgColor: panelStyle.backgroundColor,
                        };
                    }"""
                )

                assert metrics["borderTopWidth"] >= 1.0, f"Expected >= 1px border, got {metrics}"
                assert metrics["borderTopStyle"] == "solid", f"Expected solid border, got {metrics}"
                assert metrics["barHeight"] >= 8.0, f"Expected >= 8px inner progress bar height, got {metrics}"

                border_rgb = _parse_rgb_func(metrics["borderTopColor"])
                track_bg_rgb = _parse_rgb_func(metrics["trackBgColor"])

                panel_rgb_matches = re.findall(r"rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+(?:\s*,\s*[\d.]+)?\)", metrics["panelBgImage"])
                panel_colors = [_parse_rgb_func(c) for c in panel_rgb_matches]
                if not panel_colors:
                    panel_colors = [_parse_rgb_func(metrics["panelBgColor"])]

                for panel_rgb in panel_colors:
                    ratio = _contrast_ratio(border_rgb, panel_rgb)
                    assert ratio >= 3.0, (
                        f"Rendered borderTopColor {border_rgb} contrast against .panel {panel_rgb} "
                        f"is {ratio:.2f}:1, expected >= 3.0:1"
                    )

                track_ratio = _contrast_ratio(border_rgb, track_bg_rgb)
                assert track_ratio >= 3.0, (
                    f"Rendered borderTopColor {border_rgb} contrast against track bg {track_bg_rgb} "
                    f"is {track_ratio:.2f}:1, expected >= 3.0:1"
                )
            finally:
                browser.close()
    finally:
        server.shutdown()

