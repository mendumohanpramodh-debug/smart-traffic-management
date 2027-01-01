"""Node.js vm + mock DOM tests and static CSP assertions for diagnostics_modal.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_PATH = REPO_ROOT / "dashboard" / "static" / "js" / "diagnostics_modal.js"

NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const jsPath = process.argv[1];
const testCode = process.argv[2];
const source = fs.readFileSync(jsPath, 'utf8');

function createMockDOM() {
  const cspViolations = [];

  class MockElement {
    constructor(tagName, ownerDocument) {
      this.tagName = String(tagName || 'div').toUpperCase();
      this.ownerDocument = ownerDocument;
      this.children = [];
      this.parentNode = null;
      this.attributes = {};
      this.listeners = {};
      this.className = '';
      this.textContent = '';
      this.disabled = false;
      this.hidden = false;
      this.type = '';
    }

    get firstChild() {
      return this.children.length > 0 ? this.children[0] : null;
    }

    set innerHTML(val) {
      cspViolations.push('innerHTML:' + String(val));
      throw new Error('CSP violation: innerHTML assignment is forbidden');
    }

    set outerHTML(val) {
      cspViolations.push('outerHTML:' + String(val));
      throw new Error('CSP violation: outerHTML assignment is forbidden');
    }

    insertAdjacentHTML(pos, val) {
      cspViolations.push('insertAdjacentHTML:' + String(pos) + ':' + String(val));
      throw new Error('CSP violation: insertAdjacentHTML is forbidden');
    }

    appendChild(child) {
      if (child.parentNode) {
        child.parentNode.removeChild(child);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    }

    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx === -1) {
        throw new Error('Child not found');
      }
      this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    }

    setAttribute(name, value) {
      this.attributes[String(name)] = String(value);
    }

    getAttribute(name) {
      const key = String(name);
      return Object.prototype.hasOwnProperty.call(this.attributes, key)
        ? this.attributes[key]
        : null;
    }

    addEventListener(eventName, handler) {
      if (!this.listeners[eventName]) {
        this.listeners[eventName] = [];
      }
      this.listeners[eventName].push(handler);
    }

    click() {
      const handlers = this.listeners.click || [];
      for (const fn of handlers) {
        fn({ target: this, currentTarget: this, preventDefault() {} });
      }
    }
  }

  const doc = {
    createElement(tagName) {
      return new MockElement(tagName, doc);
    },
    write() {
      cspViolations.push('document.write');
      throw new Error('CSP violation: document.write is forbidden');
    }
  };

  function walk(node, acc) {
    acc.push(node);
    for (const child of node.children) {
      walk(child, acc);
    }
    return acc;
  }

  function collectText(node) {
    let out = node.textContent || '';
    for (const child of node.children) {
      out += '\n' + collectText(child);
    }
    return out;
  }

  function findAll(root, predicate) {
    return walk(root, []).filter(predicate);
  }

  return { doc, MockElement, cspViolations, walk, collectText, findAll };
}

const dom = createMockDOM();
const sandbox = {
  window: {},
  document: dom.doc,
  module: { exports: {} },
  console,
  JSON,
  Object,
  Array,
  String,
  Number,
  Boolean,
  Math,
  RegExp,
  Error,
  TypeError
};
sandbox.globalThis = sandbox;
sandbox.self = sandbox.window;

const context = vm.createContext(sandbox);
vm.runInContext(source, context, { filename: jsPath });

const helpers = {
  api: sandbox.window.TrafficDiagnosticsModal,
  moduleExports: sandbox.module.exports,
  dom,
  createContainer() {
    return dom.doc.createElement('div');
  }
};

const runner = new Function('helpers', testCode);
const result = runner(helpers);
process.stdout.write(JSON.stringify({ result, cspViolations: dom.cspViolations }));
"""


def _run_node(test_body: str) -> dict:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime not available")

    proc = subprocess.run(
        [node_bin, "-e", NODE_HARNESS, str(JS_PATH), test_body],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, (
        f"Node execution failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    payload = json.loads(proc.stdout)
    assert payload["cspViolations"] == [], f"Runtime CSP violations: {payload['cspViolations']}"
    return payload["result"]


def test_dual_environment_exports():
    res = _run_node(
        """
        const { api, moduleExports } = helpers;
        return {
          hasWindowApi: Boolean(api),
          sameReference: api === moduleExports,
          exportsKeys: Object.keys(api).sort()
        };
        """
    )
    assert res["hasWindowApi"] is True
    assert res["sameReference"] is True
    assert "normalizeDiagnosticsPayload" in res["exportsKeys"]
    assert "createDiagnosticsView" in res["exportsKeys"]


def test_normalize_healthy_payload():
    res = _run_node(
        """
        const { api } = helpers;
        const normalized = api.normalizeDiagnosticsPayload(
          {
            status: 'ok',
            uptime_seconds: 8104,
            database: { reachable: true, integrity_ok: true },
            worker: { running: true, mode: 'live', source: 'rtsp://10.0.0.5:554/stream1' },
            active_lanes_count: 4
          },
          {
            version: '2.4.0',
            python_version: '3.12.4'
          }
        );
        return {
          normalized,
          parsedBundle: JSON.parse(normalized.copyableBundle)
        };
        """
    )
    norm = res["normalized"]
    assert norm["status"] == "ok"
    assert norm["version"] == "2.4.0"
    assert norm["pythonVersion"] == "3.12.4"
    assert norm["uptimeFormatted"] == "2h 15m 04s"
    assert norm["database"] == {"reachable": True, "integrityOk": True}
    assert norm["worker"] == {"running": True, "mode": "live"}
    assert norm["activeLanesCount"] == 4
    assert norm["cameraSource"] == "rtsp://10.0.0.5:554/stream1"
    assert len(norm["checks"]) == 4
    assert all(check["ok"] is True for check in norm["checks"])
    assert res["parsedBundle"]["status"] == "ok"
    assert res["parsedBundle"]["version"] == "2.4.0"


def test_normalize_degraded_database_overrides_ok_status():
    res = _run_node(
        """
        const { api } = helpers;
        const unreachable = api.normalizeDiagnosticsPayload(
          {
            status: 'ok',
            database: { reachable: false, integrity_ok: false },
            worker: { running: true, mode: 'live' },
            active_lanes_count: 2
          },
          { version: '2.4.0', python_version: '3.12.0' }
        );
        const integrityFailed = api.normalizeDiagnosticsPayload(
          {
            status: 'ok',
            database: { reachable: true, integrity_ok: false },
            worker: { running: true, mode: 'live' },
            active_lanes_count: 2
          },
          { version: '2.4.0', python_version: '3.12.0' }
        );
        return { unreachable, integrityFailed };
        """
    )
    for case in (res["unreachable"], res["integrityFailed"]):
        assert case["status"] == "degraded"
        integrity_check = next(c for c in case["checks"] if c["name"] == "Database Integrity")
        assert integrity_check["ok"] is False

    unreachable_db = next(
        c for c in res["unreachable"]["checks"] if c["name"] == "Database Reachable"
    )
    assert unreachable_db["ok"] is False


def test_uptime_formatting_edge_cases():
    res = _run_node(
        """
        const { api } = helpers;
        return {
          zero: api.formatUptime(0),
          seconds: api.formatUptime(42),
          minutes: api.formatUptime(65),
          hours: api.formatUptime(8104),
          days: api.formatUptime(90061),
          negative: api.formatUptime(-5),
          nanVal: api.formatUptime(NaN),
          nullVal: api.formatUptime(null),
          missing: api.formatUptime(undefined)
        };
        """
    )
    assert res["zero"] == "0s"
    assert res["seconds"] == "42s"
    assert res["minutes"] == "1m 05s"
    assert res["hours"] == "2h 15m 04s"
    assert res["days"] == "1d 01h 01m 01s"
    assert res["negative"] == "unknown"
    assert res["nanVal"] == "unknown"
    assert res["nullVal"] == "unknown"
    assert res["missing"] == "unknown"


def test_url_credential_redaction():
    res = _run_node(
        """
        const { api } = helpers;
        const norm = api.normalizeDiagnosticsPayload(
          {
            status: 'ok',
            camera_source: 'rtsp://admin:s3cr3t!@192.168.1.50:554/h264?channel=1',
            database: { reachable: true, integrity_ok: true },
            worker: { running: true, mode: 'live' },
            active_lanes_count: 3
          },
          { version: '1.0.0' }
        );
        return {
          cameraSource: norm.cameraSource,
          bundle: norm.copyableBundle,
          atInPassword: api.redactCameraSource('rtsp://ops:p@ss:word@cam.internal:554/live'),
          httpAuth: api.redactCameraSource('https://user:token123@example.com/feed.mjpg'),
          cleanRtsp: api.redactCameraSource('rtsp://10.0.0.2:554/stream'),
          localPath: api.redactCameraSource('/dev/video0'),
          bareCreds: api.redactCameraSource('admin:pass123@10.0.0.9:554/live')
        };
        """
    )
    assert res["cameraSource"] == "rtsp://[REDACTED]@192.168.1.50:554/h264?channel=1"
    assert "admin" not in res["cameraSource"]
    assert "s3cr3t!" not in res["cameraSource"]
    assert "s3cr3t!" not in res["bundle"]
    assert res["atInPassword"] == "rtsp://[REDACTED]@cam.internal:554/live"
    assert "p@ss:word" not in res["atInPassword"]
    assert res["httpAuth"] == "https://[REDACTED]@example.com/feed.mjpg"
    assert res["cleanRtsp"] == "rtsp://10.0.0.2:554/stream"
    assert res["localPath"] == "/dev/video0"
    assert res["bareCreds"] == "[REDACTED]@10.0.0.9:554/live"


def test_normalize_missing_and_malformed_fields():
    res = _run_node(
        """
        const { api } = helpers;
        return {
          empty: api.normalizeDiagnosticsPayload({}, {}),
          nulls: api.normalizeDiagnosticsPayload(null, undefined),
          primitives: api.normalizeDiagnosticsPayload('bad', 42),
          signalsMap: api.normalizeDiagnosticsPayload({
            status: 'running',
            database: true,
            worker: true,
            signals: { signals: { north: {}, south: {}, east: {} } }
          })
        };
        """
    )
    for key in ("empty", "nulls", "primitives"):
        data = res[key]
        assert data["status"] == "unknown"
        assert data["version"] == "unknown"
        assert data["pythonVersion"] == "unknown"
        assert data["uptimeFormatted"] == "unknown"
        assert data["database"] == {"reachable": None, "integrityOk": None}
        assert data["worker"] == {"running": None, "mode": "unknown"}
        assert data["activeLanesCount"] == 0
        assert data["cameraSource"] == "unknown"
        assert isinstance(json.loads(data["copyableBundle"]), dict)

    assert res["signalsMap"]["status"] == "ok"
    assert res["signalsMap"]["activeLanesCount"] == 3
    assert res["signalsMap"]["database"] == {"reachable": True, "integrityOk": True}
    assert res["signalsMap"]["worker"] == {"running": True, "mode": "live"}


def test_view_rendering_loading_error_and_callbacks():
    res = _run_node(
        """
        const { api, dom, createContainer } = helpers;
        const container = createContainer();
        let refreshCalls = 0;
        const copiedBundles = [];

        const view = api.createDiagnosticsView(container, {
          onRefresh() { refreshCalls += 1; },
          onCopy(bundle) { copiedBundles.push(bundle); }
        });

        const initialBundle = view.getLatestBundle();
        const region = dom.findAll(container, (n) => n.getAttribute('role') === 'region')[0];
        const refreshBtn = dom.findAll(container, (n) => n.getAttribute('data-action') === 'refresh')[0];
        const copyBtn = dom.findAll(container, (n) => n.getAttribute('data-action') === 'copy')[0];
        const errorBanner = dom.findAll(container, (n) => n.getAttribute('role') === 'alert')[0];

        // Clicking copy before update should not fire callback (button disabled)
        copyBtn.click();
        const copiedBeforeUpdate = copiedBundles.length;

        // Refresh callback works when not loading
        refreshBtn.click();
        const refreshAfterFirstClick = refreshCalls;

        // Loading state disables refresh and sets aria-busy
        view.setLoading(true);
        const busyWhenLoading = region.getAttribute('aria-busy');
        const refreshDisabledWhenLoading = refreshBtn.disabled;
        refreshBtn.click();
        const refreshWhileLoading = refreshCalls;

        // Error banner displays message
        view.setError('Backend status endpoint timed out');
        const errorVisible = !errorBanner.hidden;
        const errorText = errorBanner.textContent;

        // Update renders data, clears loading and error, enables copy
        view.update(
          {
            status: 'ok',
            uptime_seconds: 8104,
            database: { reachable: true, integrity_ok: true },
            worker: { running: true, mode: 'live', source: 'rtsp://user:pw@10.1.2.3/cam' },
            active_lanes_count: 4
          },
          { version: '3.1.0', python_version: '3.12.2' }
        );

        const busyAfterUpdate = region.getAttribute('aria-busy');
        const errorHiddenAfterUpdate = errorBanner.hidden;
        const badge = dom.findAll(container, (n) => n.getAttribute('data-status') !== null)[0];
        const checkItems = dom.findAll(container, (n) => n.getAttribute('data-check-ok') !== null);

        copyBtn.click();
        const latestBundle = view.getLatestBundle();

        return {
          initialBundle,
          regionRole: region.getAttribute('role'),
          regionAriaLabel: region.getAttribute('aria-label'),
          copiedBeforeUpdate,
          refreshAfterFirstClick,
          busyWhenLoading,
          refreshDisabledWhenLoading,
          refreshWhileLoading,
          errorVisible,
          errorText,
          busyAfterUpdate,
          errorHiddenAfterUpdate,
          badgeStatus: badge.getAttribute('data-status'),
          badgeText: badge.textContent,
          checksCount: checkItems.length,
          copiedBundlesCount: copiedBundles.length,
          copiedMatchesLatest: copiedBundles[0] === latestBundle,
          renderedText: dom.collectText(container)
        };
        """
    )
    assert res["initialBundle"] is None
    assert res["regionRole"] == "region"
    assert res["regionAriaLabel"] == "System Diagnostics"
    assert res["copiedBeforeUpdate"] == 0
    assert res["refreshAfterFirstClick"] == 1
    assert res["busyWhenLoading"] == "true"
    assert res["refreshDisabledWhenLoading"] is True
    assert res["refreshWhileLoading"] == 1
    assert res["errorVisible"] is True
    assert res["errorText"] == "Backend status endpoint timed out"
    assert res["busyAfterUpdate"] == "false"
    assert res["errorHiddenAfterUpdate"] is True
    assert res["badgeStatus"] == "ok"
    assert res["badgeText"] == "HEALTHY"
    assert res["checksCount"] == 4
    assert res["copiedBundlesCount"] == 1
    assert res["copiedMatchesLatest"] is True
    assert "3.1.0" in res["renderedText"]
    assert "2h 15m 04s" in res["renderedText"]
    assert "rtsp://[REDACTED]@10.1.2.3/cam" in res["renderedText"]
    assert "pw" not in res["renderedText"]


def test_view_xss_safety():
    res = _run_node(
        """
        const { api, dom, createContainer } = helpers;
        const container = createContainer();
        const view = api.createDiagnosticsView(container, {});

        const xssPayload = '<img src=x onerror="alert(1)"><script>window.pwned=true</script>';
        view.update(
          {
            status: 'degraded',
            database: { reachable: false, integrity_ok: false },
            worker: { running: false, mode: xssPayload, source: 'rtsp://u:p@host/' + xssPayload },
            active_lanes_count: 1
          },
          { version: xssPayload, python_version: xssPayload }
        );
        view.setError(xssPayload);

        const allTags = dom.walk(container, []).map((n) => n.tagName);
        const text = dom.collectText(container);
        return {
          hasScriptTag: allTags.includes('SCRIPT'),
          hasImgTag: allTags.includes('IMG'),
          containsLiteralText: text.includes(xssPayload)
        };
        """
    )
    assert res["hasScriptTag"] is False
    assert res["hasImgTag"] is False
    assert res["containsLiteralText"] is True


def test_static_csp_compliance():
    source = JS_PATH.read_text(encoding="utf-8")

    assert "'use strict'" in source or '"use strict"' in source

    forbidden_patterns = [
        (r"\beval\s*\(", "eval()", 0),
        (r"\bnew\s+Function\b", "new Function", 0),
        (r"\bFunction\s*\(", "Function()", 0),
        (r"\.innerHTML\b", "innerHTML", 0),
        (r"\.outerHTML\b", "outerHTML", 0),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML", 0),
        (r"\bdocument\.write\b", "document.write", 0),
        (r"javascript:", "javascript: URI", re.IGNORECASE),
        (r"\bon[a-z]+\s*=\s*['\"]", "inline event handler", re.IGNORECASE),
        (r"https?://", "external CDN URL", re.IGNORECASE),
    ]
    for pattern, label, flags in forbidden_patterns:
        assert re.search(pattern, source, flags=flags) is None, (
            f"Forbidden CSP pattern detected in {JS_PATH.name}: {label}"
        )
