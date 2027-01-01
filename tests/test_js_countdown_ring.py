"""Unit and CSP compliance tests for dashboard/static/js/countdown_ring.js."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
JS_FILE = REPO_ROOT / "dashboard" / "static" / "js" / "countdown_ring.js"
NODE_BIN = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="Node.js is required to test countdown_ring.js")


def _run_node(script: str) -> dict:
    """Execute a Node.js snippet and parse its JSON stdout."""
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Node exited with {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


MOCK_DOM_JS = r"""
function createMockElement(tagName, namespaceURI) {
  const attrs = {};
  const children = [];
  let _textContent = '';
  const el = {
    tagName: String(tagName).toUpperCase(),
    namespaceURI: namespaceURI || null,
    parentNode: null,
    ownerDocument: null,
    children,
    get firstChild() {
      return children.length > 0 ? children[0] : null;
    },
    get textContent() {
      return _textContent;
    },
    set textContent(v) {
      _textContent = String(v == null ? '' : v);
    },
    setAttribute(name, value) {
      attrs[String(name)] = String(value);
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    hasAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name);
    },
    getAttributes() {
      return Object.assign({}, attrs);
    },
    appendChild(child) {
      if (child.parentNode && typeof child.parentNode.removeChild === 'function') {
        child.parentNode.removeChild(child);
      }
      child.parentNode = el;
      children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx !== -1) {
        children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    findByClass(className) {
      const cls = (attrs['class'] || '').split(/\s+/);
      if (cls.includes(className)) return el;
      for (const c of children) {
        const found = c.findByClass(className);
        if (found) return found;
      }
      return null;
    },
  };
  return el;
}

function createMockDocument() {
  const doc = {
    createElement(tag) {
      const el = createMockElement(tag, null);
      el.ownerDocument = doc;
      return el;
    },
    createElementNS(ns, tag) {
      const el = createMockElement(tag, ns);
      el.ownerDocument = doc;
      return el;
    },
  };
  return doc;
}
"""


def test_module_and_browser_vm_exports() -> None:
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(JS_FILE))}, 'utf8');

// 1. Node CommonJS/vm export
const cjsSandbox = {{ module: {{ exports: {{}} }}, Math, Number, String, Object, Date }};
vm.runInNewContext(code, cjsSandbox);
const cjsApi = cjsSandbox.module.exports;

// 2. Browser window global export
const browserWindow = {{}};
const browserSandbox = {{ window: browserWindow, Math, Number, String, Object, Date }};
vm.runInNewContext(code, browserSandbox);
const winApi = browserWindow.TrafficCountdownRing;

console.log(JSON.stringify({{
  cjsHasCompute: typeof cjsApi.computeRingState === 'function',
  cjsHasCreate: typeof cjsApi.createCountdownRing === 'function',
  winHasCompute: typeof winApi.computeRingState === 'function',
  winHasCreate: typeof winApi.createCountdownRing === 'function',
}}));
"""
    res = _run_node(script)
    assert res == {
        "cjsHasCompute": True,
        "cjsHasCreate": True,
        "winHasCompute": True,
        "winHasCreate": True,
    }


def test_compute_ring_state_geometry_clamping_and_phases() -> None:
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(JS_FILE))}, 'utf8');
const sandbox = {{ module: {{ exports: {{}} }}, Math, Number, String, Object, Date }};
vm.runInNewContext(code, sandbox);
const {{ computeRingState }} = sandbox.module.exports;

const results = {{
  full: computeRingState({{ remainingSeconds: 30, totalSeconds: 30, phase: 'GREEN', radius: 36 }}),
  half: computeRingState({{ remainingSeconds: 15, totalSeconds: 30, phase: 'YELLOW', radius: 36 }}),
  zero: computeRingState({{ remainingSeconds: 0, totalSeconds: 30, phase: 'RED', radius: 36 }}),
  overflow: computeRingState({{ remainingSeconds: 45, totalSeconds: 30, phase: 'GREEN', radius: 36 }}),
  negative: computeRingState({{ remainingSeconds: -5, totalSeconds: 30, phase: 'RED', radius: 36 }}),
  zeroTotal: computeRingState({{ remainingSeconds: 10, totalSeconds: 0, phase: 'RED', radius: 36 }}),
  negativeTotal: computeRingState({{ remainingSeconds: 10, totalSeconds: -20, phase: 'RED', radius: 36 }}),
  nanInputs: computeRingState({{ remainingSeconds: NaN, totalSeconds: NaN, phase: 'GREEN', radius: -10 }}),
  singleDigit: computeRingState({{ remainingSeconds: 5, totalSeconds: 30, phase: 'YELLOW', radius: 50 }}),
  emergencyPhase: computeRingState({{ remainingSeconds: 12, totalSeconds: 20, phase: 'EMERGENCY', radius: 36 }}),
  emergencyFlag: computeRingState({{ remainingSeconds: 12, totalSeconds: 20, phase: 'GREEN', emergency: true, radius: 36 }}),
  lowercasePhase: computeRingState({{ remainingSeconds: 8, totalSeconds: 16, phase: 'green', radius: 36 }}),
}};

console.log(JSON.stringify(results));
"""
    res = _run_node(script)
    circ_36 = 2 * math.pi * 36

    # Full
    assert res["full"]["progress"] == pytest.approx(1.0)
    assert res["full"]["circumference"] == pytest.approx(circ_36)
    assert res["full"]["strokeDashoffset"] == pytest.approx(0.0)
    assert res["full"]["label"] == "30s"
    assert res["full"]["phaseClass"] == "phase-green"

    # Half
    assert res["half"]["progress"] == pytest.approx(0.5)
    assert res["half"]["strokeDashoffset"] == pytest.approx(circ_36 * 0.5)
    assert res["half"]["label"] == "15s"
    assert res["half"]["phaseClass"] == "phase-yellow"

    # Zero
    assert res["zero"]["progress"] == pytest.approx(0.0)
    assert res["zero"]["strokeDashoffset"] == pytest.approx(circ_36)
    assert res["zero"]["label"] == "00s"
    assert res["zero"]["phaseClass"] == "phase-red"

    # Overflow clamping
    assert res["overflow"]["remainingSeconds"] == 30
    assert res["overflow"]["progress"] == pytest.approx(1.0)
    assert res["overflow"]["strokeDashoffset"] == pytest.approx(0.0)
    assert res["overflow"]["label"] == "30s"

    # Negative remaining clamping
    assert res["negative"]["remainingSeconds"] == 0
    assert res["negative"]["progress"] == pytest.approx(0.0)
    assert res["negative"]["strokeDashoffset"] == pytest.approx(circ_36)
    assert res["negative"]["label"] == "00s"

    # Zero & negative total safety (no NaN / division by zero)
    for key in ("zeroTotal", "negativeTotal", "nanInputs"):
        item = res[key]
        assert item["totalSeconds"] == 0
        assert item["remainingSeconds"] == 0
        assert item["progress"] == 0
        assert not math.isnan(item["strokeDashoffset"])
        assert item["strokeDashoffset"] == pytest.approx(circ_36)
        assert item["label"] == "00s"

    # Custom radius & zero-padded single-digit label
    assert res["singleDigit"]["radius"] == 50
    assert res["singleDigit"]["circumference"] == pytest.approx(2 * math.pi * 50)
    assert res["singleDigit"]["label"] == "05s"

    # Emergency phase via phase name or boolean flag
    assert res["emergencyPhase"]["phaseClass"] == "phase-emergency"
    assert res["emergencyPhase"]["phase"] == "EMERGENCY"
    assert res["emergencyFlag"]["phaseClass"] == "phase-emergency"
    assert res["emergencyFlag"]["phase"] == "EMERGENCY"
    assert res["emergencyFlag"]["emergency"] is True

    # Case-insensitive phase normalization
    assert res["lowercasePhase"]["phase"] == "GREEN"
    assert res["lowercasePhase"]["phaseClass"] == "phase-green"


def test_create_countdown_ring_server_sync_ticks_resync_and_aria() -> None:
    script = f"""
const fs = require('fs');
const vm = require('vm');
{MOCK_DOM_JS}
const code = fs.readFileSync({json.dumps(str(JS_FILE))}, 'utf8');
const doc = createMockDocument();
const sandbox = {{
  module: {{ exports: {{}} }},
  document: doc,
  Math, Number, String, Object, Date, TypeError,
}};
vm.runInNewContext(code, sandbox);
const {{ createCountdownRing }} = sandbox.module.exports;

let now = 10000;
const container = doc.createElement('div');
const ring = createCountdownRing(container, {{
  radius: 40,
  strokeWidth: 5,
  nowFn: () => now,
}});

// Sync from server: 20s remaining out of 40s, GREEN on North lane
const snapSync = ring.syncFromServer({{
  remainingSeconds: 20,
  totalSeconds: 40,
  phase: 'GREEN',
  lane: 'North',
  emergency: false,
}});

const wrapper = container.firstChild;
const progressEl = wrapper.findByClass('countdown-ring-progress');
const labelEl = wrapper.findByClass('countdown-ring-label');

const afterSyncDom = {{
  role: wrapper.getAttribute('role'),
  cls: wrapper.getAttribute('class'),
  ariaMin: wrapper.getAttribute('aria-valuemin'),
  ariaMax: wrapper.getAttribute('aria-valuemax'),
  ariaNow: wrapper.getAttribute('aria-valuenow'),
  ariaText: wrapper.getAttribute('aria-valuetext'),
  ariaLabel: wrapper.getAttribute('aria-label'),
  dashoffset: Number(progressEl.getAttribute('stroke-dashoffset')),
  label: labelEl.textContent,
}};

// Advance 5.5s smoothly via nowFn
now = 15500;
const snapTick1 = ring.tick();
const afterTick1Dom = {{
  ariaNow: wrapper.getAttribute('aria-valuenow'),
  label: labelEl.textContent,
  dashoffset: Number(progressEl.getAttribute('stroke-dashoffset')),
}};

// Explicit nowMs earlier than anchor (backward clock skew guard)
const snapSkew = ring.tick(9000);

// Advance past zero -> must floor at 0
const snapZero = ring.tick(50000);
const afterZeroDom = {{
  ariaNow: wrapper.getAttribute('aria-valuenow'),
  label: labelEl.textContent,
  dashoffset: Number(progressEl.getAttribute('stroke-dashoffset')),
}};

// Server re-sync snaps immediately to authoritative state (EMERGENCY override)
now = 51000;
const snapResync = ring.syncFromServer({{
  remainingSeconds: 12,
  totalSeconds: 15,
  phase: 'GREEN',
  lane: 'East',
  emergency: true,
}});
const afterResyncDom = {{
  cls: wrapper.getAttribute('class'),
  ariaMax: wrapper.getAttribute('aria-valuemax'),
  ariaNow: wrapper.getAttribute('aria-valuenow'),
  ariaLabel: wrapper.getAttribute('aria-label'),
  label: labelEl.textContent,
}};

// Snapshot immutability check
const snapCopy = ring.getSnapshot();
snapCopy.remainingSeconds = 999;
const snapUnchanged = ring.getSnapshot().remainingSeconds;

// Destroy detaches element
ring.destroy();
const afterDestroyChildren = container.children.length;

console.log(JSON.stringify({{
  snapSync,
  afterSyncDom,
  snapTick1,
  afterTick1Dom,
  snapSkew,
  snapZero,
  afterZeroDom,
  snapResync,
  afterResyncDom,
  snapUnchanged,
  afterDestroyChildren,
}}));
"""
    res = _run_node(script)
    circ_40 = 2 * math.pi * 40

    # After initial server sync
    assert res["snapSync"]["remainingSeconds"] == pytest.approx(20.0)
    assert res["snapSync"]["progress"] == pytest.approx(0.5)
    assert res["snapSync"]["lane"] == "North"
    assert res["afterSyncDom"]["role"] == "progressbar"
    assert res["afterSyncDom"]["cls"] == "countdown-ring phase-green"
    assert res["afterSyncDom"]["ariaMin"] == "0"
    assert res["afterSyncDom"]["ariaMax"] == "40"
    assert res["afterSyncDom"]["ariaNow"] == "20"
    assert res["afterSyncDom"]["ariaText"] == "20s"
    assert "North" in res["afterSyncDom"]["ariaLabel"]
    assert "GREEN" in res["afterSyncDom"]["ariaLabel"]
    assert "20s" in res["afterSyncDom"]["ariaLabel"]
    assert res["afterSyncDom"]["dashoffset"] == pytest.approx(circ_40 * 0.5)
    assert res["afterSyncDom"]["label"] == "20s"

    # After 5.5s smooth tick
    assert res["snapTick1"]["remainingSeconds"] == pytest.approx(14.5)
    assert res["snapTick1"]["progress"] == pytest.approx(14.5 / 40.0)
    assert res["afterTick1Dom"]["ariaNow"] == "14.5"
    assert res["afterTick1Dom"]["label"] == "15s"
    assert res["afterTick1Dom"]["dashoffset"] == pytest.approx(circ_40 * (1 - 14.5 / 40.0))

    # Backward clock skew does not increase remaining above anchor
    assert res["snapSkew"]["remainingSeconds"] == pytest.approx(20.0)

    # Zero floor
    assert res["snapZero"]["remainingSeconds"] == 0
    assert res["snapZero"]["progress"] == 0
    assert res["afterZeroDom"]["ariaNow"] == "0"
    assert res["afterZeroDom"]["label"] == "00s"
    assert res["afterZeroDom"]["dashoffset"] == pytest.approx(circ_40)

    # Re-sync snap on server update
    assert res["snapResync"]["remainingSeconds"] == 12
    assert res["snapResync"]["totalSeconds"] == 15
    assert res["snapResync"]["phase"] == "EMERGENCY"
    assert res["snapResync"]["phaseClass"] == "phase-emergency"
    assert res["afterResyncDom"]["cls"] == "countdown-ring phase-emergency"
    assert res["afterResyncDom"]["ariaMax"] == "15"
    assert res["afterResyncDom"]["ariaNow"] == "12"
    assert "East" in res["afterResyncDom"]["ariaLabel"]
    assert "EMERGENCY" in res["afterResyncDom"]["ariaLabel"]
    assert res["afterResyncDom"]["label"] == "12s"

    # Snapshot immutability & destroy
    assert res["snapUnchanged"] == 12
    assert res["afterDestroyChildren"] == 0


def test_static_csp_compliance() -> None:
    source = JS_FILE.read_text(encoding="utf-8")

    # Must use strict mode inside IIFE
    assert "'use strict'" in source

    # Zero CDN / external script URLs (allow only the W3C SVG XML namespace literal)
    urls = re.findall(r"https?://[^\s'\"`]+", source, flags=re.IGNORECASE)
    assert all(url == "http://www.w3.org/2000/svg" for url in urls), f"Unexpected external URLs: {urls}"
    assert not re.search(r"(cdn\.|unpkg\.com|jsdelivr\.net|cdnjs\.|googleapis\.com|cloudflare\.com)", source, re.IGNORECASE)

    # Zero unsafe DOM/JS evaluation primitives
    forbidden_patterns = [
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\bon(?:click|load|error|mouseover|focus|change|input)\s*=",
    ]
    for pattern in forbidden_patterns:
        assert not re.search(pattern, source), f"CSP violation pattern found: {pattern}"
