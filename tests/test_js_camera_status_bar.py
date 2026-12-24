"""Tests for dashboard/static/js/camera_status_bar.js via Node.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_PATH = REPO_ROOT / "dashboard" / "static" / "js" / "camera_status_bar.js"


def _run_node(script: str) -> dict:
    """Execute a Node.js snippet and parse its JSON stdout."""
    node = shutil.which("node")
    assert node is not None, "Node.js executable is required to run JS component tests"
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _node_harness_prefix() -> str:
    """Return JS helper code that loads camera_status_bar.js into a lightweight DOM vm sandbox."""
    js_path_lit = json.dumps(str(JS_PATH))
    return f"""
const fs = require('fs');
const vm = require('vm');

function createMockDOM() {{
  function makeElement(tagName, ownerDoc) {{
    const attrs = Object.create(null);
    const listeners = Object.create(null);
    const children = [];
    let _textContent = '';

    const el = {{
      tagName: String(tagName).toUpperCase(),
      ownerDocument: ownerDoc,
      className: '',
      children,
      parentNode: null,
      get firstChild() {{
        return children.length > 0 ? children[0] : null;
      }},
      get textContent() {{
        if (children.length === 0) return _textContent;
        return children.map((c) => c.textContent).join('');
      }},
      set textContent(val) {{
        children.length = 0;
        _textContent = val == null ? '' : String(val);
      }},
      setAttribute(name, value) {{
        attrs[String(name)] = String(value);
      }},
      getAttribute(name) {{
        return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
      }},
      hasAttribute(name) {{
        return Object.prototype.hasOwnProperty.call(attrs, name);
      }},
      getAttributes() {{
        return Object.assign({{}}, attrs);
      }},
      appendChild(child) {{
        child.parentNode = el;
        children.push(child);
        return child;
      }},
      removeChild(child) {{
        const idx = children.indexOf(child);
        if (idx !== -1) {{
          children.splice(idx, 1);
          child.parentNode = null;
        }}
        return child;
      }},
      addEventListener(type, fn) {{
        if (!listeners[type]) listeners[type] = [];
        listeners[type].push(fn);
      }},
      dispatchEvent(evt) {{
        const list = listeners[evt.type] || [];
        for (const fn of list) {{
          fn(evt);
        }}
      }},
      queryAll(predicate) {{
        const out = [];
        function walk(node) {{
          for (const child of node.children) {{
            if (predicate(child)) out.push(child);
            walk(child);
          }}
        }}
        walk(el);
        return out;
      }},
    }};
    return el;
  }}

  const doc = {{
    createElement(tag) {{
      return makeElement(tag, doc);
    }},
  }};
  return doc;
}}

function loadInVm() {{
  const code = fs.readFileSync({js_path_lit}, 'utf8');
  const doc = createMockDOM();
  const win = {{ document: doc }};
  const mod = {{ exports: {{}} }};
  const sandbox = {{
    window: win,
    document: doc,
    module: mod,
    exports: mod.exports,
  }};
  vm.runInNewContext(code, sandbox, {{ filename: 'camera_status_bar.js' }});
  return {{
    api: win.TrafficCameraStatusBar,
    moduleExports: mod.exports,
    document: doc,
  }};
}}
"""


class TestModuleExports:
    """Verify UMD-style browser global and Node vm/CommonJS exports."""

    def test_exports_in_browser_vm_and_commonjs(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api, moduleExports } = loadInVm();
const requiredApi = require("""
            + json.dumps(str(JS_PATH))
            + """);
console.log(JSON.stringify({
  hasWindowGlobal: Boolean(api && typeof api.classifyCameraBadge === 'function' && typeof api.createCameraStatusBar === 'function'),
  hasVmModuleExports: Boolean(moduleExports && typeof moduleExports.classifyCameraBadge === 'function' && typeof moduleExports.createCameraStatusBar === 'function'),
  sameVmReference: api === moduleExports,
  hasRequireExports: Boolean(requiredApi && typeof requiredApi.classifyCameraBadge === 'function' && typeof requiredApi.createCameraStatusBar === 'function'),
}));
"""
        )
        assert result["hasWindowGlobal"] is True
        assert result["hasVmModuleExports"] is True
        assert result["sameVmReference"] is True
        assert result["hasRequireExports"] is True


class TestClassifyCameraBadge:
    """Verify pure classifier behavior across healthy, degraded, offline, unknown, and edge inputs."""

    def test_online_healthy_camera(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const badge = api.classifyCameraBadge({
  status: 'online',
  fps: 29.8,
  latencyMs: 85,
  blackFrame: false,
  frozen: false,
});
console.log(JSON.stringify(badge));
"""
        )
        assert result == {
            "level": "online",
            "label": "Online",
            "fpsText": "29.8 fps",
            "latencyText": "85 ms",
            "warnings": [],
        }

    def test_degraded_on_low_fps(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const defaultLow = api.classifyCameraBadge({ status: 'online', fps: 3.2, latencyMs: 100 });
const customLow = api.classifyCameraBadge({ status: 'online', fps: 12, minFps: 15, latencyMs: 100 });
const exactThreshold = api.classifyCameraBadge({ status: 'online', fps: 5, minFps: 5, latencyMs: 100 });
const zeroFps = api.classifyCameraBadge({ status: 'online', fps: 0, latencyMs: 100 });
console.log(JSON.stringify({ defaultLow, customLow, exactThreshold, zeroFps }));
"""
        )
        assert result["defaultLow"]["level"] == "degraded"
        assert result["defaultLow"]["label"] == "Degraded"
        assert result["defaultLow"]["fpsText"] == "3.2 fps"
        assert "Low FPS" in result["defaultLow"]["warnings"]

        assert result["customLow"]["level"] == "degraded"
        assert "Low FPS" in result["customLow"]["warnings"]

        assert result["exactThreshold"]["level"] == "online"
        assert result["exactThreshold"]["warnings"] == []

        assert result["zeroFps"]["level"] == "degraded"
        assert result["zeroFps"]["fpsText"] == "0.0 fps"
        assert "Low FPS" in result["zeroFps"]["warnings"]

    def test_degraded_on_high_latency(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const defaultHigh = api.classifyCameraBadge({ status: 'online', fps: 24, latencyMs: 650 });
const customHigh = api.classifyCameraBadge({ status: 'online', fps: 24, latencyMs: 250, maxLatencyMs: 200 });
const exactThreshold = api.classifyCameraBadge({ status: 'online', fps: 24, latencyMs: 500, maxLatencyMs: 500 });
console.log(JSON.stringify({ defaultHigh, customHigh, exactThreshold }));
"""
        )
        assert result["defaultHigh"]["level"] == "degraded"
        assert result["defaultHigh"]["latencyText"] == "650 ms"
        assert "High latency" in result["defaultHigh"]["warnings"]

        assert result["customHigh"]["level"] == "degraded"
        assert "High latency" in result["customHigh"]["warnings"]

        assert result["exactThreshold"]["level"] == "online"
        assert result["exactThreshold"]["warnings"] == []

    def test_degraded_on_black_frame_and_frozen(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const black = api.classifyCameraBadge({ status: 'online', fps: 25, latencyMs: 50, blackFrame: true });
const frozen = api.classifyCameraBadge({ status: 'online', fps: 25, latencyMs: 50, frozen: true });
const combined = api.classifyCameraBadge({
  status: 'online',
  fps: 2,
  latencyMs: 900,
  blackFrame: true,
  frozen: true,
});
console.log(JSON.stringify({ black, frozen, combined }));
"""
        )
        assert result["black"]["level"] == "degraded"
        assert result["black"]["warnings"] == ["Black frame"]

        assert result["frozen"]["level"] == "degraded"
        assert result["frozen"]["warnings"] == ["Frozen"]

        assert result["combined"]["level"] == "degraded"
        assert result["combined"]["warnings"] == ["Low FPS", "High latency", "Black frame", "Frozen"]

    def test_offline_and_disconnected_statuses(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const offline = api.classifyCameraBadge({ status: 'offline', fps: 0, latencyMs: 0 });
const disconnected = api.classifyCameraBadge({ status: 'DISCONNECTED', fps: 0, blackFrame: true });
console.log(JSON.stringify({ offline, disconnected }));
"""
        )
        assert result["offline"]["level"] == "offline"
        assert result["offline"]["label"] == "Offline"
        assert result["disconnected"]["level"] == "offline"
        assert result["disconnected"]["label"] == "Offline"

    def test_unknown_and_missing_status(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const empty = api.classifyCameraBadge({});
const undef = api.classifyCameraBadge();
const explicitUnknown = api.classifyCameraBadge({ status: 'unknown' });
const nullStatus = api.classifyCameraBadge({ status: null });
console.log(JSON.stringify({ empty, undef, explicitUnknown, nullStatus }));
"""
        )
        for key in ("empty", "undef", "explicitUnknown", "nullStatus"):
            assert result[key]["level"] == "unknown"
            assert result[key]["label"] == "Unknown"
            assert result[key]["fpsText"] == "-- fps"
            assert result[key]["latencyText"] == "-- ms"
            assert result[key]["warnings"] == []

    def test_non_finite_inputs_handled_safely(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api } = loadInVm();
const nanInputs = api.classifyCameraBadge({
  status: 'online',
  fps: Number.NaN,
  latencyMs: Number.NaN,
  minFps: Number.NaN,
  maxLatencyMs: Number.NaN,
});
const infInputs = api.classifyCameraBadge({
  status: 'online',
  fps: Infinity,
  latencyMs: -Infinity,
  minFps: Infinity,
  maxLatencyMs: -10,
});
const stringInputs = api.classifyCameraBadge({
  status: 'online',
  fps: 'not-a-number',
  latencyMs: null,
});
const negativeInputs = api.classifyCameraBadge({
  status: 'online',
  fps: -5,
  latencyMs: -20,
});
console.log(JSON.stringify({ nanInputs, infInputs, stringInputs, negativeInputs }));
"""
        )
        for key in ("nanInputs", "infInputs", "stringInputs", "negativeInputs"):
            assert result[key]["level"] == "online"
            assert result[key]["fpsText"] == "-- fps"
            assert result[key]["latencyText"] == "-- ms"
            assert result[key]["warnings"] == []


class TestCreateCameraStatusBar:
    """Verify DOM rendering, accessibility attributes, XSS safety, and selection callbacks."""

    def test_fleet_summary_counts_and_aria_structure(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api, document } = loadInVm();
const container = document.createElement('div');
const bar = api.createCameraStatusBar(container, {});
const summary = bar.update([
  { id: 'cam-north', status: 'online', fps: 24, latencyMs: 80 },
  { id: 'cam-south', status: 'online', fps: 25, latencyMs: 95 },
  { id: 'cam-east', status: 'online', fps: 22, latencyMs: 110 },
  { id: 'cam-west', status: 'online', fps: 2.5, latencyMs: 620, blackFrame: true },
]);

const summaryEl = container.queryAll((n) => n.getAttribute('aria-live') === 'polite')[0];
const pills = container.queryAll((n) => n.tagName === 'BUTTON');
const westPill = pills[3];
const westWarnings = westPill.queryAll((n) => n.className === 'camera-status-warning').map((n) => n.textContent);

console.log(JSON.stringify({
  containerRole: container.getAttribute('role'),
  containerAriaLabel: container.getAttribute('aria-label'),
  summaryText: summaryEl ? summaryEl.textContent : null,
  summaryReturn: summary,
  pillCount: pills.length,
  firstPill: {
    cameraId: pills[0].getAttribute('data-camera-id'),
    level: pills[0].getAttribute('data-status-level'),
    hasDot: pills[0].queryAll((n) => n.className.includes('camera-status-dot') && n.getAttribute('aria-hidden') === 'true').length === 1,
    idText: pills[0].queryAll((n) => n.className === 'camera-status-id')[0].textContent,
    labelText: pills[0].queryAll((n) => n.className === 'camera-status-label')[0].textContent,
    fpsText: pills[0].queryAll((n) => n.className === 'camera-status-fps')[0].textContent,
    latencyText: pills[0].queryAll((n) => n.className === 'camera-status-latency')[0].textContent,
  },
  westLevel: westPill.getAttribute('data-status-level'),
  westWarnings,
}));
"""
        )
        assert result["containerRole"] == "region"
        assert result["containerAriaLabel"] == "Camera status"
        assert result["summaryText"] == "3/4 Online \u00b7 1 Degraded"
        assert result["summaryReturn"]["online"] == 3
        assert result["summaryReturn"]["degraded"] == 1
        assert result["summaryReturn"]["total"] == 4
        assert result["pillCount"] == 4

        first = result["firstPill"]
        assert first["cameraId"] == "cam-north"
        assert first["level"] == "online"
        assert first["hasDot"] is True
        assert first["idText"] == "cam-north"
        assert first["labelText"] == "Online"
        assert first["fpsText"] == "24.0 fps"
        assert first["latencyText"] == "80 ms"

        assert result["westLevel"] == "degraded"
        assert result["westWarnings"] == ["Low FPS", "High latency", "Black frame"]

    def test_xss_safe_camera_ids(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api, document } = loadInVm();
const container = document.createElement('div');
const bar = api.createCameraStatusBar(container, {});
const payload = '<img src=x onerror=alert(1)><script>evil()</script>';
bar.update([
  { id: payload, status: 'online', fps: 20, latencyMs: 50 },
]);
const idEl = container.queryAll((n) => n.className === 'camera-status-id')[0];
const injectedTags = container.queryAll((n) => n.tagName === 'IMG' || n.tagName === 'SCRIPT');
console.log(JSON.stringify({
  renderedText: idEl.textContent,
  expectedText: payload,
  injectedCount: injectedTags.length,
}));
"""
        )
        assert result["renderedText"] == result["expectedText"]
        assert result["injectedCount"] == 0

    def test_selection_callback_click_and_keyboard(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api, document } = loadInVm();
const container = document.createElement('div');
const selected = [];
const bar = api.createCameraStatusBar(container, {
  onCameraSelect(cameraId) {
    selected.push(cameraId);
  },
});
bar.update([
  { id: 'cam-1', status: 'online', fps: 30, latencyMs: 40 },
  { id: 'cam-2', status: 'offline' },
  { id: 'cam-3', status: 'online', fps: 2, latencyMs: 120 },
]);

const pills = container.queryAll((n) => n.tagName === 'BUTTON');
pills[0].dispatchEvent({ type: 'click' });
const pressedAfterClick = pills.map((p) => p.getAttribute('aria-pressed'));

let enterPrevented = false;
pills[1].dispatchEvent({
  type: 'keydown',
  key: 'Enter',
  preventDefault() { enterPrevented = true; },
});

let spacePrevented = false;
pills[2].dispatchEvent({
  type: 'keydown',
  key: ' ',
  preventDefault() { spacePrevented = true; },
});
const pressedAfterKeys = pills.map((p) => p.getAttribute('aria-pressed'));

// Non-activation key should not trigger selection.
pills[0].dispatchEvent({ type: 'keydown', key: 'Tab' });

console.log(JSON.stringify({
  selected,
  pressedAfterClick,
  pressedAfterKeys,
  enterPrevented,
  spacePrevented,
  selectedId: bar.getSelectedCameraId(),
}));
"""
        )
        assert result["selected"] == ["cam-1", "cam-2", "cam-3"]
        assert result["pressedAfterClick"] == ["true", "false", "false"]
        assert result["pressedAfterKeys"] == ["false", "false", "true"]
        assert result["enterPrevented"] is True
        assert result["spacePrevented"] is True
        assert result["selectedId"] == "cam-3"

    def test_empty_camera_list_and_reupdate(self) -> None:
        result = _run_node(
            _node_harness_prefix()
            + """
const { api, document } = loadInVm();
const container = document.createElement('div');
const bar = api.createCameraStatusBar(container, {});

const emptySummary = bar.update([]);
const summaryEl = container.queryAll((n) => n.getAttribute('aria-live') === 'polite')[0];
const emptyNotice = container.queryAll((n) => n.className === 'camera-status-empty');
const emptyPills = container.queryAll((n) => n.tagName === 'BUTTON');

bar.update([{ id: 'cam-a', status: 'online', fps: 20, latencyMs: 60 }]);
const countAfterFirst = container.queryAll((n) => n.tagName === 'BUTTON').length;

bar.update([
  { id: 'cam-a', status: 'offline' },
  { id: 'cam-b', status: 'unknown' },
]);
const countAfterSecond = container.queryAll((n) => n.tagName === 'BUTTON').length;
const finalSummaryText = summaryEl.textContent;

console.log(JSON.stringify({
  emptySummary,
  emptyNoticeCount: emptyNotice.length,
  emptyPillCount: emptyPills.length,
  countAfterFirst,
  countAfterSecond,
  finalSummaryText,
}));
"""
        )
        assert result["emptySummary"]["total"] == 0
        assert result["emptySummary"]["text"] == "0/0 Online"
        assert result["emptyNoticeCount"] == 1
        assert result["emptyPillCount"] == 0
        assert result["countAfterFirst"] == 1
        assert result["countAfterSecond"] == 2
        assert result["finalSummaryText"] == "0/2 Online \u00b7 1 Offline \u00b7 1 Unknown"


@pytest.fixture(scope="module")
def js_source() -> str:
    assert JS_PATH.is_file(), f"Expected JS file at {JS_PATH}"
    return JS_PATH.read_text(encoding="utf-8")


class TestStaticCspCompliance:
    """Static analysis assertions ensuring strict CSP compliance and zero external dependencies."""

    def test_uses_strict_mode(self, js_source: str) -> None:
        assert "'use strict';" in js_source or '"use strict";' in js_source

    def test_zero_cdn_or_external_urls(self, js_source: str) -> None:
        assert not re.search(r"https?://", js_source, re.IGNORECASE)
        assert not re.search(r"//(?:cdn|unpkg|jsdelivr|cdnjs)", js_source, re.IGNORECASE)

    def test_zero_unsafe_dom_or_eval_apis(self, js_source: str) -> None:
        forbidden_patterns = [
            r"\binnerHTML\b",
            r"\bouterHTML\b",
            r"\binsertAdjacentHTML\b",
            r"\bdocument\.write\b",
            r"\beval\s*\(",
            r"\bnew\s+Function\b",
            r"\bon(?:click|load|error|keydown|keyup|mouseover)\s*=",
        ]
        for pattern in forbidden_patterns:
            assert not re.search(pattern, js_source, re.IGNORECASE), (
                f"Forbidden CSP pattern matched in {JS_PATH.name}: {pattern}"
            )
