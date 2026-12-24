"""Unit and CSP tests for dashboard/static/js/violation_triage.js.

Runs the frontend module inside Node.js using ``vm`` and a lightweight mock DOM
with zero dependency on ``cv2``, ``PyYAML``, or YOLO weights.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "dashboard" / "static" / "js" / "violation_triage.js"

MOCK_DOM_JS = r"""
function createMockDocument() {
  function makeElement(tagName) {
    const tag = String(tagName || "div").toUpperCase();
    const attrs = {};
    const listeners = {};
    const el = {
      tagName: tag,
      nodeType: 1,
      ownerDocument: null,
      parentNode: null,
      children: [],
      className: "",
      value: "",
      _textContent: "",
      get textContent() {
        if (this.children.length === 0) {
          return this._textContent;
        }
        return this._textContent + this.children.map((c) => c.textContent).join("");
      },
      set textContent(v) {
        this._textContent = v == null ? "" : String(v);
        this.children = [];
      },
      get innerHTML() {
        return "";
      },
      set innerHTML(_v) {
        throw new Error("CSP violation: innerHTML assignment is forbidden");
      },
      get outerHTML() {
        return "";
      },
      set outerHTML(_v) {
        throw new Error("CSP violation: outerHTML assignment is forbidden");
      },
      get firstChild() {
        return this.children.length > 0 ? this.children[0] : null;
      },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx !== -1) {
          this.children.splice(idx, 1);
          child.parentNode = null;
        }
        return child;
      },
      setAttribute(name, value) {
        const key = String(name);
        if (/^on[a-z]+$/i.test(key)) {
          throw new Error("CSP violation: inline event handler attribute " + key);
        }
        attrs[key] = String(value);
        if (key === "class") this.className = String(value);
        if (key === "value") this.value = String(value);
      },
      getAttribute(name) {
        const key = String(name);
        return Object.prototype.hasOwnProperty.call(attrs, key) ? attrs[key] : null;
      },
      hasAttribute(name) {
        return Object.prototype.hasOwnProperty.call(attrs, String(name));
      },
      getAttributes() {
        return Object.assign({}, attrs);
      },
      addEventListener(type, fn) {
        (listeners[type] = listeners[type] || []).push(fn);
      },
      removeEventListener(type, fn) {
        if (!listeners[type]) return;
        const idx = listeners[type].indexOf(fn);
        if (idx !== -1) listeners[type].splice(idx, 1);
      },
      dispatchEvent(event) {
        const ev = Object.assign(
          {
            target: this,
            defaultPrevented: false,
            preventDefault() {
              this.defaultPrevented = true;
            },
          },
          event || {}
        );
        const list = (listeners[ev.type] || []).slice();
        for (const fn of list) {
          fn(ev);
        }
        return ev;
      },
      listenerCount(type) {
        return (listeners[type] || []).length;
      },
    };
    el.ownerDocument = doc;
    return el;
  }

  const doc = {
    createElement(tag) {
      return makeElement(tag);
    },
  };
  return doc;
}

function findAll(root, predicate, out = []) {
  if (!root) return out;
  if (predicate(root)) out.push(root);
  for (const child of root.children || []) {
    findAll(child, predicate, out);
  }
  return out;
}
"""


def _run_node_vm(script_body: str) -> dict:
    """Execute a Node.js script that loads violation_triage.js in a vm context."""
    if shutil.which("node") is None:
        pytest.skip("node runtime not available")

    harness = f"""
const fs = require("fs");
const vm = require("vm");
const JS_PATH = {json.dumps(str(JS_PATH))};
const SOURCE = fs.readFileSync(JS_PATH, "utf8");
{MOCK_DOM_JS}

function loadInVm(extraSandbox = {{}}) {{
  const sandbox = Object.assign(
    {{
      console,
      Date,
      Math,
      JSON,
      Object,
      Array,
      String,
      Number,
      Boolean,
      RegExp,
      Error,
    }},
    extraSandbox
  );
  vm.runInNewContext(SOURCE, sandbox, {{ filename: "violation_triage.js" }});
  return sandbox;
}}

const result = (function () {{
{script_body}
}})();
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, (
        f"Node.js harness failed (exit {proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_static_csp_and_module_contract():
    assert JS_PATH.is_file(), f"Missing {JS_PATH}"
    source = JS_PATH.read_text(encoding="utf-8")

    # Must use strict mode inside an IIFE and expose both browser & CommonJS hooks.
    assert "'use strict'" in source or '"use strict"' in source
    assert re.search(r"\(\s*function\s*\(", source), "Expected IIFE wrapper"
    assert "TrafficViolationTriage" in source
    assert "module.exports" in source

    # Strict CSP: no dynamic code execution, HTML injection sinks, inline handlers, or external CDNs.
    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\b", "new Function is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden"),
        (r"\bouterHTML\b", "outerHTML is forbidden"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden"),
        (r"\bdocument\.write\b", "document.write is forbidden"),
        (r"""\bon(?:click|load|error|mouseover|focus|change|input)\s*=""", "inline event handler is forbidden"),
        (r"https?://", "external/CDN URLs are forbidden"),
    ]
    for pattern, message in forbidden_patterns:
        assert not re.search(pattern, source, re.IGNORECASE), message


def test_dual_environment_exports_and_status_enum():
    result = _run_node_vm(
        """
        const browserSandbox = loadInVm({ window: {} });
        const cjsSandbox = loadInVm({ module: { exports: {} } });
        const browserApi = browserSandbox.window.TrafficViolationTriage;
        const cjsApi = cjsSandbox.module.exports;
        return {
          browserExported: Boolean(browserApi && typeof browserApi.filterViolations === "function"),
          cjsExported: Boolean(cjsApi && typeof cjsApi.filterViolations === "function"),
          status: browserApi.STATUS,
          validStatuses: browserApi.VALID_STATUSES,
          decisionStatuses: browserApi.DECISION_STATUSES,
        };
        """
    )
    assert result["browserExported"] is True
    assert result["cjsExported"] is True
    assert result["status"] == {
        "PENDING": "pending",
        "CONFIRMED": "confirmed",
        "DISMISSED": "dismissed",
    }
    assert result["validStatuses"] == ["pending", "confirmed", "dismissed"]
    assert result["decisionStatuses"] == ["confirmed", "dismissed"]


def test_filter_violations_case_insensitive_newest_first_and_pure():
    result = _run_node_vm(
        """
        const api = loadInVm({ module: { exports: {} } }).module.exports;
        const items = [
          {
            id: 1,
            ts: "2026-05-01T10:00:00Z",
            lane_id: "North",
            type: "red_light",
            vehicle_class: "car",
            status: "pending",
            details: "Crossed stopline on red",
          },
          {
            id: 2,
            ts: "2026-05-01T12:30:00Z",
            lane_id: "south",
            type: "footpath",
            vehicle_class: "motorcycle",
            status: "confirmed",
            details: "Sidewalk encroachment",
          },
          {
            id: 3,
            ts: "2026-05-01T11:15:00Z",
            lane_id: "NORTH",
            type: "Red_Light",
            vehicle_class: "bus",
            status: "dismissed",
            reviewerNote: "Emergency escort vehicle",
          },
          {
            id: 4,
            ts: null,
            lane_id: "east",
            type: "red_light",
            vehicle_class: "truck",
          },
        ];
        const originalOrder = items.map((x) => x.id);

        const allNewest = api.filterViolations(items, {});
        const northRed = api.filterViolations(items, { lane: "north", type: "RED_LIGHT" });
        const pendingOnly = api.filterViolations(items, { status: "PENDING" });
        const searchEscort = api.filterViolations(items, { search: "ESCORT" });
        const searchAllToken = api.filterViolations(items, { status: "all", lane: "ALL", type: "all" });
        const afterOrder = items.map((x) => x.id);

        return {
          originalOrder,
          afterOrder,
          allNewestIds: allNewest.map((x) => x.id),
          northRedIds: northRed.map((x) => x.id),
          pendingOnlyIds: pendingOnly.map((x) => x.id),
          searchEscortIds: searchEscort.map((x) => x.id),
          searchAllCount: searchAllToken.length,
          emptyInput: api.filterViolations(null, { status: "pending" }),
        };
        """
    )
    assert result["originalOrder"] == result["afterOrder"]
    # Newest-first: 12:30 (2), 11:15 (3), 10:00 (1), missing ts last (4)
    assert result["allNewestIds"] == [2, 3, 1, 4]
    assert result["northRedIds"] == [3, 1]
    assert result["pendingOnlyIds"] == [1, 4]
    assert result["searchEscortIds"] == [3]
    assert result["searchAllCount"] == 4
    assert result["emptyInput"] == []


def test_compute_triage_counts():
    result = _run_node_vm(
        """
        const api = loadInVm({ module: { exports: {} } }).module.exports;
        return {
          mixed: api.computeTriageCounts([
            { id: 1, status: "pending" },
            { id: 2, status: "CONFIRMED" },
            { id: 3, status: "dismissed" },
            { id: 4 },
            { id: 5, status: "unknown_value" },
          ]),
          empty: api.computeTriageCounts([]),
          invalid: api.computeTriageCounts(null),
        };
        """
    )
    assert result["mixed"] == {
        "total": 5,
        "pending": 3,
        "confirmed": 1,
        "dismissed": 1,
    }
    assert result["empty"] == {"total": 0, "pending": 0, "confirmed": 0, "dismissed": 0}
    assert result["invalid"] == {"total": 0, "pending": 0, "confirmed": 0, "dismissed": 0}


def test_controller_decisions_validation_navigation_and_callback():
    result = _run_node_vm(
        """
        const api = loadInVm({ module: { exports: {} } }).module.exports;
        const decisions = [];
        const ctrl = api.createViolationTriageController({
          items: [
            { id: "v-1", ts: "2026-05-01T09:00:00Z", lane_id: "north", type: "red_light" },
            { id: "v-2", ts: "2026-05-01T11:00:00Z", lane_id: "south", type: "footpath" },
            { id: "v-3", ts: "2026-05-01T10:00:00Z", lane_id: "east", type: "red_light" },
          ],
          onDecision(payload) {
            decisions.push(payload);
          },
        });

        // Initial selection is newest item ("v-2").
        const initialSelected = ctrl.getSelectedItem().id;
        const next1 = ctrl.selectNext().id;       // v-3
        const next2 = ctrl.selectNext().id;       // v-1
        const nextClamped = ctrl.selectNext().id; // still v-1
        const prev1 = ctrl.selectPrev().id;       // v-3
        const prev2 = ctrl.selectPrev().id;       // v-2
        const prevClamped = ctrl.selectPrev().id; // still v-2

        // Invalid status must throw and not invoke callback.
        let invalidStatusErr = null;
        try {
          ctrl.decide("v-2", "pending", "nope");
        } catch (err) {
          invalidStatusErr = err.message;
        }

        let unknownStatusErr = null;
        try {
          ctrl.decide("v-2", "escalated", "nope");
        } catch (err) {
          unknownStatusErr = err.message;
        }

        // Dismiss without note or whitespace-only note must throw.
        let dismissEmptyErr = null;
        try {
          ctrl.decide("v-2", "dismissed", "   ");
        } catch (err) {
          dismissEmptyErr = err.message;
        }

        // Unknown violation ID must throw.
        let unknownIdErr = null;
        try {
          ctrl.decide("v-999", "confirmed", "ok");
        } catch (err) {
          unknownIdErr = err.message;
        }

        const callbacksBeforeValid = decisions.length;

        // Valid confirm (optional note).
        const confirmDecision = ctrl.decide("v-2", "confirmed", "  Clear red-light crossing  ");
        // Valid dismiss (non-empty note required).
        const dismissDecision = ctrl.decide("v-3", "dismissed", "  False positive shadow  ");

        // Filter to pending only -> only v-1 remains and becomes selected.
        const pendingFiltered = ctrl.setFilters({ status: "pending" });
        const selectedAfterFilter = ctrl.getSelectedItem();

        // Empty controller navigation safety.
        const emptyCtrl = api.createViolationTriageController({ items: [] });

        return {
          initialSelected,
          next1,
          next2,
          nextClamped,
          prev1,
          prev2,
          prevClamped,
          invalidStatusErr,
          unknownStatusErr,
          dismissEmptyErr,
          unknownIdErr,
          callbacksBeforeValid,
          confirmDecision,
          dismissDecision,
          decisions,
          counts: ctrl.getCounts(),
          pendingFilteredIds: pendingFiltered.map((x) => x.id),
          selectedAfterFilterId: selectedAfterFilter ? selectedAfterFilter.id : null,
          emptySelectedIndex: emptyCtrl.getSelectedIndex(),
          emptyNext: emptyCtrl.selectNext(),
          emptyPrev: emptyCtrl.selectPrev(),
        };
        """
    )

    assert result["initialSelected"] == "v-2"
    assert result["next1"] == "v-3"
    assert result["next2"] == "v-1"
    assert result["nextClamped"] == "v-1"
    assert result["prev1"] == "v-3"
    assert result["prev2"] == "v-2"
    assert result["prevClamped"] == "v-2"

    assert result["invalidStatusErr"] is not None
    assert result["unknownStatusErr"] is not None
    assert result["dismissEmptyErr"] is not None
    assert result["unknownIdErr"] is not None
    assert result["callbacksBeforeValid"] == 0

    assert result["confirmDecision"]["violationId"] == "v-2"
    assert result["confirmDecision"]["status"] == "confirmed"
    assert result["confirmDecision"]["note"] == "Clear red-light crossing"
    assert isinstance(result["confirmDecision"]["reviewedAt"], str) and "T" in result["confirmDecision"]["reviewedAt"]

    assert result["dismissDecision"]["violationId"] == "v-3"
    assert result["dismissDecision"]["status"] == "dismissed"
    assert result["dismissDecision"]["note"] == "False positive shadow"
    assert len(result["decisions"]) == 2

    assert result["counts"] == {"total": 3, "pending": 1, "confirmed": 1, "dismissed": 1}
    assert result["pendingFilteredIds"] == ["v-1"]
    assert result["selectedAfterFilterId"] == "v-1"
    assert result["emptySelectedIndex"] == -1
    assert result["emptyNext"] is None
    assert result["emptyPrev"] is None


def test_mount_safe_url_validation_and_xss_neutralization():
    result = _run_node_vm(
        """
        const doc = createMockDocument();
        const sandbox = loadInVm({ window: {}, document: doc });
        const api = sandbox.window.TrafficViolationTriage;

        const urlChecks = {
          validStatic: api.isSafeEvidenceUrl("/static/evidence/v1.jpg"),
          validApi: api.isSafeEvidenceUrl("/api/violations/42/snapshot?size=thumb"),
          blockJs: api.isSafeEvidenceUrl("javascript:alert(1)"),
          blockHttps: api.isSafeEvidenceUrl("https://evil.example/x.jpg"),
          blockHttp: api.isSafeEvidenceUrl("http://evil.example/x.jpg"),
          blockProtoRelative: api.isSafeEvidenceUrl("//evil.example/x.jpg"),
          blockData: api.isSafeEvidenceUrl("data:image/svg+xml,<svg onload=alert(1)>"),
          blockBackslash: api.isSafeEvidenceUrl("/\\\\evil.example/x.jpg"),
          blockTraversal: api.isSafeEvidenceUrl("/static/../secret.jpg"),
          blockControl: api.isSafeEvidenceUrl("/static/a\\nb.jpg"),
          blockEmpty: api.isSafeEvidenceUrl(""),
        };

        const xssPayload = '<script>alert("xss")</script><img src=x onerror=alert(1)>';
        const ctrl = api.createViolationTriageController({
          items: [
            {
              id: 101,
              ts: "2026-05-01T12:00:00Z",
              lane_id: xssPayload,
              type: "red_light",
              vehicle_class: '" onclick="alert(1)',
              details: xssPayload,
              snapshot: "/static/evidence/v101.jpg",
            },
            {
              id: 102,
              ts: "2026-05-01T11:00:00Z",
              lane_id: "south",
              type: "footpath",
              snapshot: "javascript:alert(1)",
            },
            {
              id: 103,
              ts: "2026-05-01T10:00:00Z",
              lane_id: "east",
              type: "red_light",
              evidenceUrl: "https://external.invalid/evil.jpg",
            },
          ],
        });

        const container = doc.createElement("div");
        const mounted = api.mountViolationTriage(container, ctrl);

        const imgs = findAll(container, (el) => el.tagName === "IMG");
        const imgSrcs = imgs.map((el) => el.getAttribute("src"));
        const fallbacks = findAll(
          container,
          (el) => (el.className || "").includes("triage-evidence-fallback")
        );
        const scriptEls = findAll(container, (el) => el.tagName === "SCRIPT");
        const detailPane = findAll(
          container,
          (el) => (el.className || "").includes("triage-detail")
        )[0];

        mounted.destroy();

        return {
          urlChecks,
          imgSrcs,
          fallbackCount: fallbacks.length,
          scriptCount: scriptEls.length,
          detailContainsLiteralXssText: detailPane.textContent.includes(xssPayload),
          containerChildrenAfterDestroy: container.children.length,
        };
        """
    )

    checks = result["urlChecks"]
    assert checks["validStatic"] is True
    assert checks["validApi"] is True
    for bad_key in (
        "blockJs",
        "blockHttps",
        "blockHttp",
        "blockProtoRelative",
        "blockData",
        "blockBackslash",
        "blockTraversal",
        "blockControl",
        "blockEmpty",
    ):
        assert checks[bad_key] is False, f"Expected {bad_key} to be rejected"

    # Only v101 has a safe relative '/' URL (rendered in gallery card + detail pane).
    assert result["imgSrcs"] == ["/static/evidence/v101.jpg", "/static/evidence/v101.jpg"]
    # v102 (javascript:) and v103 (https://) must render fallback nodes instead of <img>.
    assert result["fallbackCount"] == 2
    assert result["scriptCount"] == 0
    assert result["detailContainsLiteralXssText"] is True
    assert result["containerChildrenAfterDestroy"] == 0


def test_mount_interactive_keyboard_and_decision_controls():
    result = _run_node_vm(
        """
        const doc = createMockDocument();
        const sandbox = loadInVm({ window: {}, document: doc });
        const api = sandbox.window.TrafficViolationTriage;
        const decisions = [];
        const ctrl = api.createViolationTriageController({
          items: [
            { id: 1, ts: "2026-05-01T12:00:00Z", lane_id: "north", type: "red_light", snapshot: "/img/1.jpg" },
            { id: 2, ts: "2026-05-01T11:00:00Z", lane_id: "south", type: "footpath", snapshot: "/img/2.jpg" },
          ],
          onDecision(d) {
            decisions.push(d);
          },
        });

        const container = doc.createElement("div");
        const handle = api.mountViolationTriage(container, ctrl);
        const rootSection = container.children[0];

        // Keyboard 'j' advances to item 2.
        const evJ = rootSection.dispatchEvent({ type: "keydown", key: "j", target: rootSection });
        const afterJ = ctrl.getSelectedItem().id;

        // Keyboard 'j' inside a TEXTAREA must NOT hijack typing.
        const noteInput = findAll(container, (el) => el.tagName === "TEXTAREA")[0];
        rootSection.dispatchEvent({ type: "keydown", key: "k", target: noteInput });
        const afterKInTextarea = ctrl.getSelectedItem().id;

        // Keyboard 'ArrowUp' on root moves back to item 1.
        rootSection.dispatchEvent({ type: "keydown", key: "ArrowUp", target: rootSection });
        const afterArrowUp = ctrl.getSelectedItem().id;

        // Clicking Dismiss with empty note displays an alert and does not record a decision.
        const dismissBtn1 = findAll(container, (el) => el.getAttribute("data-action") === "dismiss")[0];
        dismissBtn1.dispatchEvent({ type: "click" });
        const alertText = findAll(container, (el) => el.getAttribute("role") === "alert")[0].textContent;
        const decisionsAfterBadDismiss = decisions.length;

        // Entering a note and clicking Dismiss succeeds.
        const noteInput2 = findAll(container, (el) => el.tagName === "TEXTAREA")[0];
        noteInput2.value = "Camera glare false trigger";
        const dismissBtn2 = findAll(container, (el) => el.getAttribute("data-action") === "dismiss")[0];
        dismissBtn2.dispatchEvent({ type: "click" });

        // Select next via Next button and click Confirm.
        const nextBtn = findAll(container, (el) => el.getAttribute("data-action") === "next")[0];
        nextBtn.dispatchEvent({ type: "click" });
        const confirmBtn = findAll(container, (el) => el.getAttribute("data-action") === "confirm")[0];
        confirmBtn.dispatchEvent({ type: "click" });

        const summaryText = findAll(container, (el) => el.getAttribute("role") === "status")[0].textContent;
        handle.destroy();

        return {
          jPrevented: evJ.defaultPrevented,
          afterJ,
          afterKInTextarea,
          afterArrowUp,
          alertText,
          decisionsAfterBadDismiss,
          decisions,
          summaryText,
          rootKeydownListenersAfterDestroy: rootSection.listenerCount("keydown"),
        };
        """
    )

    assert result["jPrevented"] is True
    assert result["afterJ"] == 2
    assert result["afterKInTextarea"] == 2
    assert result["afterArrowUp"] == 1
    assert "note" in result["alertText"].lower()
    assert result["decisionsAfterBadDismiss"] == 0
    assert len(result["decisions"]) == 2
    assert result["decisions"][0]["violationId"] == 1
    assert result["decisions"][0]["status"] == "dismissed"
    assert result["decisions"][0]["note"] == "Camera glare false trigger"
    assert result["decisions"][1]["violationId"] == 2
    assert result["decisions"][1]["status"] == "confirmed"
    assert "Confirmed: 1" in result["summaryText"]
    assert "Dismissed: 1" in result["summaryText"]
    assert result["rootKeydownListenersAfterDestroy"] == 0
