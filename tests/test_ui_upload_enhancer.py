from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_PATH = REPO_ROOT / "dashboard" / "app.py"
JS_PATH = REPO_ROOT / "dashboard" / "static" / "js" / "upload_enhancer.js"
CSS_PATH = REPO_ROOT / "dashboard" / "static" / "css" / "upload_dropzone.css"
PARTIAL_PATH = REPO_ROOT / "dashboard" / "templates" / "partials" / "upload_dropzone.html"
TEMPLATES_DIR = REPO_ROOT / "dashboard" / "templates"


def _load_server_allowed_video() -> set[str]:
    try:
        from dashboard.app import ALLOWED_VIDEO as imported_allowed

        return set(imported_allowed)
    except Exception:
        tree = ast.parse(APP_PATH.read_text(encoding="utf-8"), filename=str(APP_PATH))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "ALLOWED_VIDEO":
                        return set(ast.literal_eval(node.value))
        raise AssertionError("ALLOWED_VIDEO constant not found in dashboard/app.py")


ALLOWED_VIDEO = _load_server_allowed_video()


def _render_partial(**context) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )
    template = env.get_template("partials/upload_dropzone.html")
    return template.render(**context)


def test_upload_enhancer_assets_exist():
    assert JS_PATH.is_file(), f"Missing JS asset: {JS_PATH}"
    assert CSS_PATH.is_file(), f"Missing CSS asset: {CSS_PATH}"
    assert PARTIAL_PATH.is_file(), f"Missing Jinja partial: {PARTIAL_PATH}"
    assert JS_PATH.stat().st_size > 0
    assert CSS_PATH.stat().st_size > 0
    assert PARTIAL_PATH.stat().st_size > 0


@pytest.mark.parametrize("asset_path", [JS_PATH, CSS_PATH, PARTIAL_PATH])
def test_zero_cdn_or_external_urls(asset_path: Path):
    content = asset_path.read_text(encoding="utf-8")
    external_url_re = re.compile(
        r"(https?://|//cdn\.|unpkg\.com|jsdelivr\.net|cdnjs\.cloudflare\.com|fonts\.googleapis\.com)",
        re.IGNORECASE,
    )
    matches = external_url_re.findall(content)
    assert not matches, f"External/CDN reference found in {asset_path.name}: {matches}"


def test_js_strict_csp_and_safe_dom_only():
    js = JS_PATH.read_text(encoding="utf-8")
    forbidden_patterns = [
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\s*\(",
    ]
    for pattern in forbidden_patterns:
        assert not re.search(pattern, js), f"Forbidden pattern {pattern!r} found in {JS_PATH.name}"
    assert "textContent" in js
    assert "window.TrafficUploadEnhancer" in js
    assert "module.exports" in js
    assert "validateVideoFile" in js
    assert "initUploadDropzone" in js
    assert "XMLHttpRequest" in js
    assert "aria-valuenow" in js


def test_partial_strict_csp_no_inline_scripts_or_handlers():
    html = _render_partial()
    assert "<script" not in html.lower()
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)


def test_allowed_extension_parity_with_dashboard_app():
    js = JS_PATH.read_text(encoding="utf-8")
    js_block = re.search(r"DEFAULT_ALLOWED_EXTENSIONS\s*=\s*Object\.freeze\(\[(.*?)\]\)", js, re.S)
    assert js_block is not None, "DEFAULT_ALLOWED_EXTENSIONS not found in upload_enhancer.js"
    js_exts = set(re.findall(r'"(\.[a-z0-9]+)"', js_block.group(1)))
    assert js_exts == ALLOWED_VIDEO

    html = _render_partial()
    accept_match = re.search(r'accept="([^"]+)"', html)
    assert accept_match is not None, "File input missing accept attribute"
    html_accept_exts = {ext.strip().lower() for ext in accept_match.group(1).split(",") if ext.strip()}
    assert html_accept_exts == ALLOWED_VIDEO

    data_exts_match = re.search(r'data-allowed-extensions="([^"]+)"', html)
    assert data_exts_match is not None, "Dropzone region missing data-allowed-extensions"
    html_data_exts = {ext.strip().lower() for ext in data_exts_match.group(1).split(",") if ext.strip()}
    assert html_data_exts == ALLOWED_VIDEO


def test_partial_accessible_markup():
    html = _render_partial(max_mb=150, upload_id="custom-upload")
    assert 'role="region"' in html
    assert 'aria-label="Video upload dropzone"' in html
    assert 'role="button"' in html
    assert 'tabindex="0"' in html
    assert 'aria-live="polite"' in html
    assert "<progress" in html
    assert 'aria-valuenow="0"' in html
    assert 'aria-valuemin="0"' in html
    assert 'aria-valuemax="100"' in html
    assert 'data-max-mb="150"' in html
    assert 'id="custom-upload-region"' in html


def test_css_accessibility_and_state_rules():
    css = CSS_PATH.read_text(encoding="utf-8")
    assert ":focus-visible" in css
    assert ".is-dragover" in css
    assert ".is-error" in css
    assert ".upload-dropzone-progress" in css
    assert "prefers-reduced-motion" in css


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_js_runtime_validation_and_dropzone_controller():
    script = f"""
    const assert = require("assert");
    const enhancer = require({json.dumps(str(JS_PATH))});

    // 1. Extension parity
    assert.deepStrictEqual(
      [...enhancer.DEFAULT_ALLOWED_EXTENSIONS].sort(),
      {json.dumps(sorted(ALLOWED_VIDEO))}
    );

    // 2. validateVideoFile cases
    const ok = enhancer.validateVideoFile({{ name: "junction.MP4", size: 5 * 1024 * 1024 }});
    assert.strictEqual(ok.valid, true);
    assert.strictEqual(ok.error, null);
    assert.strictEqual(ok.formattedSize, "5.0 MB");

    const badExt = enhancer.validateVideoFile({{ name: "malware.exe", size: 1024 }});
    assert.strictEqual(badExt.valid, false);
    assert.ok(badExt.error.includes("Unsupported"));

    const tooBig = enhancer.validateVideoFile(
      {{ name: "huge.webm", size: 10 * 1024 * 1024 }},
      {{ maxBytes: 5 * 1024 * 1024 }}
    );
    assert.strictEqual(tooBig.valid, false);
    assert.ok(tooBig.error.includes("exceeds"));

    const empty = enhancer.validateVideoFile({{ name: "empty.mov", size: 0 }});
    assert.strictEqual(empty.valid, false);

    const missing = enhancer.validateVideoFile(null);
    assert.strictEqual(missing.valid, false);

    // 3. initUploadDropzone keyboard, drag-and-drop, and XHR progress
    function makeEl(tag) {{
      const attrs = {{}};
      const classes = new Set();
      const listeners = {{}};
      return {{
        tagName: tag.toUpperCase(),
        textContent: "",
        value: 0,
        max: 100,
        style: {{}},
        clicked: false,
        click() {{ this.clicked = true; }},
        focus() {{}},
        setAttribute(k, v) {{ attrs[k] = String(v); }},
        getAttribute(k) {{ return attrs[k] || null; }},
        removeAttribute(k) {{ delete attrs[k]; }},
        classList: {{
          add(c) {{ classes.add(c); }},
          remove(c) {{ classes.delete(c); }},
          toggle(c, force) {{
            if (force === undefined) {{
              if (classes.has(c)) classes.delete(c); else classes.add(c);
            }} else if (force) {{
              classes.add(c);
            }} else {{
              classes.delete(c);
            }}
          }},
          contains(c) {{ return classes.has(c); }},
        }},
        addEventListener(evt, fn) {{
          listeners[evt] = listeners[evt] || [];
          listeners[evt].push(fn);
        }},
        removeEventListener(evt, fn) {{
          listeners[evt] = (listeners[evt] || []).filter((f) => f !== fn);
        }},
        emit(evt, payload) {{
          (listeners[evt] || []).forEach((fn) => fn(payload));
        }},
      }};
    }}

    const els = {{
      "[data-upload-dropzone]": makeEl("div"),
      "[data-upload-input]": makeEl("input"),
      "[data-upload-preview]": makeEl("div"),
      "[data-upload-filename]": makeEl("span"),
      "[data-upload-filesize]": makeEl("span"),
      "[data-upload-filetype]": makeEl("span"),
      "[data-upload-message]": makeEl("p"),
      "[data-upload-progress-wrap]": makeEl("div"),
      "[data-upload-progress]": makeEl("progress"),
      "[data-upload-progress-label]": makeEl("span"),
      "[data-upload-clear]": makeEl("button"),
    }};

    const rootEl = makeEl("section");
    rootEl.querySelector = (sel) => els[sel] || null;

    const controller = enhancer.initUploadDropzone(rootEl, {{
      maxBytes: 10 * 1024 * 1024,
      csrfToken: "test-csrf",
      createXHR() {{
        const uploadListeners = {{}};
        const xhrListeners = {{}};
        return {{
          status: 202,
          responseText: JSON.stringify({{ status: "queued", job_id: "j1" }}),
          headers: {{}},
          upload: {{
            addEventListener(evt, fn) {{ uploadListeners[evt] = fn; }},
          }},
          addEventListener(evt, fn) {{ xhrListeners[evt] = fn; }},
          open() {{}},
          setRequestHeader(k, v) {{ this.headers[k] = v; }},
          send() {{
            uploadListeners.progress({{ lengthComputable: true, loaded: 50, total: 100 }});
            assert.strictEqual(els["[data-upload-progress]"].getAttribute("aria-valuenow"), "50");
            xhrListeners.load();
          }},
        }};
      }},
    }});

    // Keyboard Enter & Space trigger file picker
    let prevented = false;
    els["[data-upload-dropzone]"].emit("keydown", {{ key: "Enter", preventDefault() {{ prevented = true; }} }});
    assert.strictEqual(prevented, true);
    assert.strictEqual(els["[data-upload-input]"].clicked, true);

    els["[data-upload-input]"].clicked = false;
    els["[data-upload-dropzone]"].emit("keydown", {{ key: " ", preventDefault() {{}} }});
    assert.strictEqual(els["[data-upload-input]"].clicked, true);

    // Dragover state and drop validation
    els["[data-upload-dropzone]"].emit("dragenter", {{ preventDefault() {{}} }});
    assert.strictEqual(els["[data-upload-dropzone]"].classList.contains("is-dragover"), true);

    const sampleFile = {{ name: "demo.mp4", size: 2 * 1024 * 1024 }};
    els["[data-upload-dropzone]"].emit("drop", {{
      preventDefault() {{}},
      dataTransfer: {{ files: [sampleFile] }},
    }});
    assert.strictEqual(els["[data-upload-dropzone]"].classList.contains("is-dragover"), false);
    assert.strictEqual(els["[data-upload-filename]"].textContent, "demo.mp4");
    assert.strictEqual(els["[data-upload-filesize]"].textContent, "2.0 MB");
    assert.strictEqual(els["[data-upload-filetype]"].textContent, "MP4");

    // XHR upload progress + completion
    controller.upload().then((res) => {{
      assert.strictEqual(res.job_id, "j1");
      assert.strictEqual(els["[data-upload-progress]"].getAttribute("aria-valuenow"), "100");
      controller.destroy();
      console.log("NODE_OK");
    }}).catch((err) => {{
      console.error(err);
      process.exit(1);
    }});
    """
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "NODE_OK" in proc.stdout
