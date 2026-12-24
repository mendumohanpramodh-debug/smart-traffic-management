"""Tests for the zero-CDN Dark/Light dashboard theme system."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent
THEME_CSS = ROOT / "dashboard" / "static" / "css" / "theme.css"
THEME_JS = ROOT / "dashboard" / "static" / "js" / "theme.js"
THEME_PARTIAL = ROOT / "dashboard" / "templates" / "partials" / "theme_toggle.html"

REQUIRED_TOKENS = (
    "--bg-primary",
    "--bg-surface",
    "--bg-elevated",
    "--text-primary",
    "--text-muted",
    "--border-subtle",
    "--accent-primary",
    "--status-green",
    "--status-yellow",
    "--status-red",
    "--focus-ring",
)

FORBIDDEN_CDN_PATTERNS = ("http://", "https://", "cdn.")


def _extract_css_block(css: str, selector_pattern: str) -> str:
    match = re.search(selector_pattern + r"\s*\{([^}]*)\}", css, flags=re.DOTALL)
    assert match is not None, f"CSS block matching {selector_pattern!r} not found"
    return match.group(1)


def _extract_tokens(block: str) -> dict[str, str]:
    return {
        name: value.strip()
        for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", block)
    }


def _relative_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip("#")
    assert len(hex_color) == 6, f"Expected 6-digit hex color, got #{hex_color}"
    channels = [int(hex_color[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


class _ButtonHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.buttons: list[dict[str, str | None]] = []
        self.svgs: list[dict[str, str | None]] = []
        self.tag_stack: list[str] = []
        self.unmatched_closes: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        self.tag_stack.append(tag)
        if tag == "button":
            self.buttons.append(attr_map)
        elif tag == "svg":
            self.svgs.append(attr_map)

    def handle_endtag(self, tag: str) -> None:
        if not self.tag_stack or self.tag_stack[-1] != tag:
            self.unmatched_closes.append(tag)
        else:
            self.tag_stack.pop()


def test_theme_assets_exist():
    assert THEME_CSS.is_file(), "dashboard/static/css/theme.css is missing"
    assert THEME_JS.is_file(), "dashboard/static/js/theme.js is missing"
    assert THEME_PARTIAL.is_file(), "dashboard/templates/partials/theme_toggle.html is missing"


@pytest.mark.parametrize("asset_path", [THEME_CSS, THEME_JS, THEME_PARTIAL])
def test_theme_assets_contain_no_external_cdn_urls(asset_path: Path):
    content = asset_path.read_text(encoding="utf-8").lower()
    for pattern in FORBIDDEN_CDN_PATTERNS:
        assert pattern not in content, f"{asset_path.name} must not contain external reference {pattern!r}"


def test_theme_css_defines_dark_and_light_tokens_and_controls():
    css = THEME_CSS.read_text(encoding="utf-8")

    dark_block = _extract_css_block(css, r":root\s*,\s*\[data-theme=[\"']dark[\"']\]")
    light_block = _extract_css_block(css, r"\[data-theme=[\"']light[\"']\]")

    dark_tokens = _extract_tokens(dark_block)
    light_tokens = _extract_tokens(light_block)

    for token in REQUIRED_TOKENS:
        assert token in dark_tokens, f"Missing {token} in dark theme"
        assert token in light_tokens, f"Missing {token} in light theme"

    assert ".theme-toggle" in css, "Missing .theme-toggle styles in theme.css"
    assert "prefers-reduced-motion" in css, "Missing prefers-reduced-motion support in theme.css"


def test_theme_css_meets_wcag_aa_contrast_ratios():
    css = THEME_CSS.read_text(encoding="utf-8")
    themes = {
        "dark": _extract_tokens(_extract_css_block(css, r":root\s*,\s*\[data-theme=[\"']dark[\"']\]")),
        "light": _extract_tokens(_extract_css_block(css, r"\[data-theme=[\"']light[\"']\]")),
    }
    backgrounds = ("--bg-primary", "--bg-surface", "--bg-elevated")
    foregrounds = (
        "--text-primary",
        "--text-muted",
        "--accent-primary",
        "--status-green",
        "--status-yellow",
        "--status-red",
        "--focus-ring",
    )

    for theme_name, tokens in themes.items():
        for bg in backgrounds:
            for fg in foregrounds:
                ratio = _contrast_ratio(tokens[fg], tokens[bg])
                assert ratio >= 4.5, (
                    f"{theme_name} theme contrast between {fg} ({tokens[fg]}) and "
                    f"{bg} ({tokens[bg]}) is {ratio:.2f}:1, expected >= 4.5:1"
                )


def test_theme_js_is_csp_compliant_and_exposes_api():
    js = THEME_JS.read_text(encoding="utf-8")
    assert "stm_theme" in js
    assert "prefers-color-scheme: light" in js
    assert "TrafficTheme" in js
    for fn_name in ("getTheme", "setTheme", "toggleTheme", "initTheme"):
        assert fn_name in js, f"Missing {fn_name} in theme.js"

    # Strict CSP compliance checks: no eval or dynamic Function constructor
    assert not re.search(r"\beval\s*\(", js), "theme.js must not use eval()"
    assert not re.search(r"\bnew\s+Function\s*\(", js), "theme.js must not use new Function()"


def test_theme_js_runtime_behavior_in_node():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime unavailable")

    script = f"""
const assert = require('assert');

function makeEnv(opts) {{
  const store = Object.assign({{}}, opts.storage || {{}});
  const listeners = {{}};
  const btnAttrs = {{}};
  const labelNode = {{ textContent: 'Dark' }};
  const button = {{
    dataset: {{}},
    setAttribute(k, v) {{ btnAttrs[k] = String(v); }},
    getAttribute(k) {{ return btnAttrs[k]; }},
    querySelector(sel) {{ return sel === '[data-theme-label]' ? labelNode : null; }},
    addEventListener(evt, fn) {{
      listeners[evt] = (listeners[evt] || []).concat(fn);
    }},
    click() {{ (listeners.click || []).forEach(fn => fn()); }},
  }};

  const doc = {{
    readyState: 'complete',
    documentElement: {{ dataset: {{}} }},
    querySelectorAll(sel) {{ return sel === '[data-theme-toggle]' ? [button] : []; }},
    dispatchEvent() {{}},
  }};

  global.document = doc;
  global.localStorage = {{
    getItem(k) {{ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; }},
    setItem(k, v) {{ store[k] = String(v); }},
    removeItem(k) {{ delete store[k]; }},
  }};
  global.matchMedia = () => ({{
    matches: Boolean(opts.prefersLight),
    addEventListener() {{}},
  }});

  delete require.cache[require.resolve({json.dumps(str(THEME_JS))})];
  const api = require({json.dumps(str(THEME_JS))});
  return {{ api, doc, store, button, btnAttrs, labelNode, listeners }};
}}

// 1. Default falls back to dark
let env = makeEnv({{ prefersLight: false }});
assert.strictEqual(global.TrafficTheme, env.api);
assert.strictEqual(env.api.getTheme(), 'dark');
assert.strictEqual(env.doc.documentElement.dataset.theme, 'dark');
assert.strictEqual(env.btnAttrs['aria-pressed'], 'false');

// 2. Toggle switches to light and persists in localStorage
assert.strictEqual(env.api.toggleTheme(), 'light');
assert.strictEqual(env.doc.documentElement.dataset.theme, 'light');
assert.strictEqual(env.store.stm_theme, 'light');
assert.strictEqual(env.btnAttrs['aria-pressed'], 'true');
assert.strictEqual(env.labelNode.textContent, 'Light');

// 3. Click on toggle button flips back to dark
env.button.click();
assert.strictEqual(env.api.getTheme(), 'dark');
assert.strictEqual(env.store.stm_theme, 'dark');
assert.strictEqual(env.btnAttrs['aria-pressed'], 'false');

// 4. Re-calling initTheme does not double-bind click listener
env.api.initTheme();
assert.strictEqual((env.listeners.click || []).length, 1);

// 5. Fallback to prefers-color-scheme: light when no localStorage entry exists
env = makeEnv({{ prefersLight: true }});
assert.strictEqual(env.api.getTheme(), 'light');
assert.strictEqual(env.doc.documentElement.dataset.theme, 'light');
assert.strictEqual(env.store.stm_theme, undefined);

// 6. Persisted localStorage preference overrides OS preference
env = makeEnv({{ prefersLight: true, storage: {{ stm_theme: 'dark' }} }});
assert.strictEqual(env.api.getTheme(), 'dark');
assert.strictEqual(env.doc.documentElement.dataset.theme, 'dark');

console.log('OK');
"""
    result = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node test failed:\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
    assert "OK" in result.stdout


def test_theme_toggle_partial_renders_valid_accessible_html():
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "dashboard" / "templates")),
        autoescape=True,
    )
    template = env.get_template("partials/theme_toggle.html")

    # Default rendering (dark theme)
    html_default = template.render()
    parser = _ButtonHTMLParser()
    parser.feed(html_default)
    parser.close()

    assert not parser.tag_stack, f"Unclosed HTML tags: {parser.tag_stack}"
    assert not parser.unmatched_closes, f"Unmatched closing tags: {parser.unmatched_closes}"
    assert len(parser.buttons) == 1, "Expected exactly one <button> in theme_toggle.html"

    btn = parser.buttons[0]
    assert btn.get("type") == "button"
    assert "data-theme-toggle" in btn
    assert btn.get("aria-label") == "Toggle color theme"
    assert btn.get("aria-pressed") == "false"
    assert "theme-toggle" in (btn.get("class") or "").split()

    # Light theme rendering
    html_light = template.render(current_theme="light")
    parser_light = _ButtonHTMLParser()
    parser_light.feed(html_light)
    parser_light.close()
    assert not parser_light.tag_stack
    assert parser_light.buttons[0].get("aria-pressed") == "true"
