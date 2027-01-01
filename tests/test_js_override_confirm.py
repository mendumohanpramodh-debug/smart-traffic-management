from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
OVERRIDE_JS = ROOT / "dashboard" / "static" / "js" / "override_confirm.js"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, (
        f"Node script failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_override_confirm_static_csp_and_isolation():
    source = OVERRIDE_JS.read_text(encoding="utf-8")

    # Strict mode inside an IIFE
    assert re.search(r"""['"]use strict['"]""", source), "missing strict mode directive"
    assert re.search(r"\(\s*function\s*\(", source), "must be wrapped in an IIFE"

    # Zero CDN / external URLs
    assert "http://" not in source, "external http:// URL not allowed"
    assert "https://" not in source, "external https:// URL not allowed"
    assert "//cdn" not in source.lower(), "CDN reference not allowed"

    # Zero unsafe DOM/JS sinks
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert forbidden not in source, f"forbidden CSP sink found: {forbidden}"

    # Zero inline event handler attributes
    assert not re.search(r"""\bon[a-z]+\s*=\s*['"]""", source, re.IGNORECASE), (
        "inline event handler attribute not allowed"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_module_loading_in_browser_window_and_node_vm():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(OVERRIDE_JS))}, "utf8");

// 1. Browser-like vm context with window only
const browserWindow = {{}};
const browserCtx = vm.createContext({{ window: browserWindow }});
vm.runInContext(code, browserCtx);

// 2. CommonJS-like vm context with module.exports
const cjsModule = {{ exports: {{}} }};
const cjsCtx = vm.createContext({{ module: cjsModule, exports: cjsModule.exports }});
vm.runInContext(code, cjsCtx);

console.log(JSON.stringify({{
  hasBrowserGlobal: Boolean(browserWindow.TrafficOverrideConfirm),
  browserKeys: Object.keys(browserWindow.TrafficOverrideConfirm || {{}}).sort(),
  hasCjsExport: typeof cjsModule.exports.validateOverrideRequest === "function",
  cjsKeys: Object.keys(cjsModule.exports || {{}}).sort(),
}}));
"""
    result = _run_node(script)
    assert result["hasBrowserGlobal"] is True
    assert result["hasCjsExport"] is True
    expected_keys = [
        "STATES",
        "createOverrideConfirmController",
        "mountOverrideConfirm",
        "validateOverrideRequest",
    ]
    assert result["browserKeys"] == expected_keys
    assert result["cjsKeys"] == expected_keys


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_validate_override_request_cases():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(OVERRIDE_JS))}, "utf8");
const mod = {{ exports: {{}} }};
vm.runInContext(code, vm.createContext({{ module: mod, exports: mod.exports }}));
const {{ validateOverrideRequest }} = mod.exports;

const allowedLanes = ["north", "south", "east", "west"];

const results = {{
  validDefault: validateOverrideRequest({{
    lane: "  north  ",
    durationSeconds: 30,
    reason: "  Ambulance approaching intersection  ",
    allowedLanes,
  }}),
  validBoundaries: {{
    min: validateOverrideRequest({{
      lane: "south",
      durationSeconds: 5,
      reason: "12345",
      allowedLanes,
    }}),
    max: validateOverrideRequest({{
      lane: "east",
      durationSeconds: 120,
      reason: "Fire truck escort",
      allowedLanes,
    }}),
  }},
  customBounds: validateOverrideRequest({{
    lane: "west",
    durationSeconds: 150,
    reason: "OK",
    allowedLanes,
    minDuration: 10,
    maxDuration: 180,
    minReasonLength: 2,
  }}),
  unknownLane: validateOverrideRequest({{
    lane: "northwest",
    durationSeconds: 30,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  missingLane: validateOverrideRequest({{
    lane: "   ",
    durationSeconds: 30,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  belowMinDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 4,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  aboveMaxDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 121,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  floatDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 30.5,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  nanDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: NaN,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  infinityDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: Infinity,
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  stringDuration: validateOverrideRequest({{
    lane: "north",
    durationSeconds: "30",
    reason: "Valid operator reason",
    allowedLanes,
  }}),
  missingReason: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 30,
    reason: "",
    allowedLanes,
  }}),
  whitespaceReason: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 30,
    reason: "       ",
    allowedLanes,
  }}),
  shortReason: validateOverrideRequest({{
    lane: "north",
    durationSeconds: 30,
    reason: "hey",
    allowedLanes,
  }}),
  allInvalid: validateOverrideRequest({{
    lane: "invalid",
    durationSeconds: -1,
    reason: "no",
    allowedLanes,
  }}),
}};

console.log(JSON.stringify(results));
"""
    res = _run_node(script)

    assert res["validDefault"] == {
        "valid": True,
        "errors": {},
        "normalized": {
            "lane": "north",
            "durationSeconds": 30,
            "reason": "Ambulance approaching intersection",
        },
    }
    assert res["validBoundaries"]["min"]["valid"] is True
    assert res["validBoundaries"]["max"]["valid"] is True
    assert res["customBounds"]["valid"] is True
    assert res["customBounds"]["normalized"] == {
        "lane": "west",
        "durationSeconds": 150,
        "reason": "OK",
    }

    for key in ("unknownLane", "missingLane"):
        assert res[key]["valid"] is False
        assert "lane" in res[key]["errors"]
        assert "normalized" not in res[key]

    for key in (
        "belowMinDuration",
        "aboveMaxDuration",
        "floatDuration",
        "nanDuration",
        "infinityDuration",
        "stringDuration",
    ):
        assert res[key]["valid"] is False
        assert "durationSeconds" in res[key]["errors"]
        assert "normalized" not in res[key]

    for key in ("missingReason", "whitespaceReason", "shortReason"):
        assert res[key]["valid"] is False
        assert "reason" in res[key]["errors"]
        assert "normalized" not in res[key]

    assert res["allInvalid"]["valid"] is False
    assert set(res["allInvalid"]["errors"].keys()) == {"lane", "durationSeconds", "reason"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_controller_two_step_guard_validation_and_cancel():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(OVERRIDE_JS))}, "utf8");
const mod = {{ exports: {{}} }};
vm.runInContext(code, vm.createContext({{ module: mod, exports: mod.exports }}));
const {{ createOverrideConfirmController }} = mod.exports;

(async () => {{
  const confirmedPayloads = [];
  const submittedPayloads = [];
  let cancelCount = 0;

  const ctrl = createOverrideConfirmController({{
    allowedLanes: ["north", "south"],
    onConfirm: (payload) => confirmedPayloads.push(payload),
    onCancel: () => {{ cancelCount += 1; }},
    onSubmit: async (payload) => {{
      submittedPayloads.push(payload);
      return {{ accepted: true }};
    }},
  }});

  // Attempt submit while closed -> blocked
  const closedSubmit = await ctrl.confirmSubmit();

  // Open dialog -> editing
  const openedState = ctrl.open({{ lane: "north", durationSeconds: 30, reason: "" }});

  // Attempt submit directly from editing (accidental single click) -> blocked
  const editingSubmit = await ctrl.confirmSubmit();

  // Request confirm with invalid reason -> stays editing with errors
  const invalidConfirm = ctrl.requestConfirm();

  // Fix reason and request confirm -> transitions to confirming
  ctrl.update({{ reason: "  Emergency vehicle corridor  " }});
  const validConfirm = ctrl.requestConfirm();

  // Editing while in confirming drops back to editing so re-confirmation is required
  const afterEditState = ctrl.update({{ durationSeconds: 45 }});
  const submitAfterEdit = await ctrl.confirmSubmit();

  // Cancel resets draft, errors, normalized, and calls onCancel
  const cancelRes = ctrl.cancel();

  console.log(JSON.stringify({{
    closedSubmit,
    openedStatus: openedState.status,
    editingSubmit,
    invalidConfirmOk: invalidConfirm.ok,
    invalidConfirmStatus: invalidConfirm.state.status,
    invalidConfirmErrors: invalidConfirm.errors,
    validConfirmOk: validConfirm.ok,
    validConfirmStatus: validConfirm.state.status,
    afterEditStatus: afterEditState.status,
    submitAfterEditOk: submitAfterEdit.ok,
    cancelRes,
    confirmedPayloads,
    submittedPayloads,
    cancelCount,
  }}));
}})();
"""
    res = _run_node(script)

    assert res["closedSubmit"]["ok"] is False
    assert res["openedStatus"] == "editing"
    assert res["editingSubmit"]["ok"] is False
    assert res["invalidConfirmOk"] is False
    assert res["invalidConfirmStatus"] == "editing"
    assert "reason" in res["invalidConfirmErrors"]

    assert res["validConfirmOk"] is True
    assert res["validConfirmStatus"] == "confirming"
    assert res["confirmedPayloads"] == [
        {
            "lane": "north",
            "durationSeconds": 30,
            "reason": "Emergency vehicle corridor",
        }
    ]

    assert res["afterEditStatus"] == "editing"
    assert res["submitAfterEditOk"] is False
    assert res["submittedPayloads"] == []

    assert res["cancelRes"]["ok"] is True
    assert res["cancelRes"]["state"]["status"] == "closed"
    assert res["cancelRes"]["state"]["draft"]["reason"] == ""
    assert res["cancelRes"]["state"]["normalized"] is None
    assert res["cancelCount"] == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_controller_duplicate_submission_guard_and_async_error_recovery():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(OVERRIDE_JS))}, "utf8");
const mod = {{ exports: {{}} }};
vm.runInContext(code, vm.createContext({{ module: mod, exports: mod.exports }}));
const {{ createOverrideConfirmController }} = mod.exports;

(async () => {{
  let submitCalls = 0;
  let shouldFail = true;
  let releaseFirst;

  const ctrl = createOverrideConfirmController({{
    allowedLanes: ["north", "east"],
    onSubmit: async (payload) => {{
      submitCalls += 1;
      if (submitCalls === 1) {{
        await new Promise((resolve) => {{ releaseFirst = resolve; }});
      }}
      if (shouldFail) {{
        throw new Error("Signal controller busy (503)");
      }}
      return {{ ok: true, lane: payload.lane }};
    }},
  }});

  ctrl.open({{
    lane: "east",
    durationSeconds: 40,
    reason: "Clearing gridlock after collision",
  }});
  ctrl.requestConfirm();

  // Fire two concurrent submissions
  const firstPromise = ctrl.confirmSubmit();
  const duringSubmittingState = ctrl.getState();
  const duplicateRes = await ctrl.confirmSubmit();
  const cancelDuringSubmit = ctrl.cancel();

  // Let the first submission reject
  releaseFirst();
  const firstRes = await firstPromise;
  const afterFailureState = ctrl.getState();

  // Retry succeeds without retyping reason
  shouldFail = false;
  const retryRes = await ctrl.confirmSubmit();
  const afterSuccessState = ctrl.getState();

  console.log(JSON.stringify({{
    submitCalls,
    duringSubmittingStatus: duringSubmittingState.status,
    duringSubmittingFlag: duringSubmittingState.isSubmitting,
    duplicateRes,
    cancelDuringSubmitOk: cancelDuringSubmit.ok,
    firstRes,
    afterFailureStatus: afterFailureState.status,
    afterFailureReason: afterFailureState.draft.reason,
    afterFailureSubmitError: afterFailureState.submitError,
    retryRes,
    afterSuccessStatus: afterSuccessState.status,
    afterSuccessReason: afterSuccessState.draft.reason,
    afterSuccessSubmitError: afterSuccessState.submitError,
  }}));
}})();
"""
    res = _run_node(script)

    assert res["duringSubmittingStatus"] == "submitting"
    assert res["duringSubmittingFlag"] is True
    assert res["duplicateRes"]["ok"] is False
    assert res["duplicateRes"]["duplicate"] is True
    assert res["cancelDuringSubmitOk"] is False

    # First attempt failed -> back to confirming, error surfaced, operator's reason preserved
    assert res["firstRes"]["ok"] is False
    assert res["firstRes"]["error"] == "Signal controller busy (503)"
    assert res["afterFailureStatus"] == "confirming"
    assert res["afterFailureReason"] == "Clearing gridlock after collision"
    assert res["afterFailureSubmitError"] == "Signal controller busy (503)"

    # Retry succeeded -> closed and reset cleanly; total submit calls = 2 (not 3)
    assert res["retryRes"]["ok"] is True
    assert res["retryRes"]["result"] == {"ok": True, "lane": "east"}
    assert res["afterSuccessStatus"] == "closed"
    assert res["afterSuccessReason"] == ""
    assert res["afterSuccessSubmitError"] is None
    assert res["submitCalls"] == 2


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_mount_override_confirm_safe_dom_and_aria():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(OVERRIDE_JS))}, "utf8");

function makeElement(tagName, ownerDocument) {{
  const attrs = {{}};
  const listeners = {{}};
  const el = {{
    tagName: tagName.toUpperCase(),
    ownerDocument,
    id: "",
    name: "",
    className: "",
    value: "",
    textContent: "",
    hidden: false,
    disabled: false,
    children: [],
    setAttribute(k, v) {{ attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
    hasAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k); }},
    removeAttribute(k) {{ delete attrs[k]; }},
    appendChild(child) {{ this.children.push(child); return child; }},
    removeChild(child) {{
      const idx = this.children.indexOf(child);
      if (idx !== -1) this.children.splice(idx, 1);
      return child;
    }},
    addEventListener(type, fn) {{
      (listeners[type] = listeners[type] || []).push(fn);
    }},
    removeEventListener(type, fn) {{
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter((f) => f !== fn);
    }},
    dispatch(type, evt) {{
      (listeners[type] || []).forEach((fn) => fn(evt || {{ type, target: el }}));
    }},
  }};
  return el;
}}

function findByClass(node, cls) {{
  if (node.className === cls) return node;
  for (const child of node.children || []) {{
    const found = findByClass(child, cls);
    if (found) return found;
  }}
  return null;
}}

function findByName(node, name) {{
  if (node.name === name) return node;
  for (const child of node.children || []) {{
    const found = findByName(child, name);
    if (found) return found;
  }}
  return null;
}}

const doc = {{
  createElement(tag) {{ return makeElement(tag, doc); }},
}};
const container = makeElement("div", doc);
const win = {{ document: doc }};
const ctx = vm.createContext({{ window: win, document: doc }});
vm.runInContext(code, ctx);

(async () => {{
  const {{ createOverrideConfirmController, mountOverrideConfirm }} = win.TrafficOverrideConfirm;
  const submitted = [];
  const ctrl = createOverrideConfirmController({{
    allowedLanes: ["north", "south"],
    onSubmit: async (payload) => {{
      submitted.push(payload);
      return {{ ok: true }};
    }},
  }});

  const mounted = mountOverrideConfirm(container, ctrl);
  const dialog = mounted.element;

  const initialAttrs = {{
    role: dialog.getAttribute("role"),
    ariaModal: dialog.getAttribute("aria-modal"),
    ariaLabelledby: dialog.getAttribute("aria-labelledby"),
    ariaDescribedby: dialog.getAttribute("aria-describedby"),
    hiddenWhenClosed: dialog.hidden,
  }};

  ctrl.open({{ lane: "north", durationSeconds: 25, reason: "" }});
  const hiddenWhenOpen = dialog.hidden;

  const laneSelect = findByName(dialog, "lane");
  const durationInput = findByName(dialog, "durationSeconds");
  const reasonInput = findByName(dialog, "reason");
  const reviewBtn = findByClass(dialog, "override-confirm-review");
  const submitBtn = findByClass(dialog, "override-confirm-submit");
  const summaryText = findByClass(dialog, "override-confirm-summary-text");

  // Click review with empty reason -> stays editing
  reviewBtn.dispatch("click");
  const statusAfterInvalidClick = ctrl.getState().status;

  // Fill valid inputs via DOM events
  laneSelect.value = "south";
  laneSelect.dispatch("change");
  durationInput.value = "60";
  durationInput.dispatch("input");
  reasonInput.value = "Emergency convoy priority";
  reasonInput.dispatch("input");

  // Step 1: review
  reviewBtn.dispatch("click");
  const statusAfterReview = ctrl.getState().status;
  const renderedSummary = summaryText.textContent;

  // Step 2: confirm & submit
  submitBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));

  const statusAfterSubmit = ctrl.getState().status;
  const hiddenAfterSubmit = dialog.hidden;

  mounted.unmount();
  const containerChildrenAfterUnmount = container.children.length;

  console.log(JSON.stringify({{
    initialAttrs,
    hiddenWhenOpen,
    statusAfterInvalidClick,
    statusAfterReview,
    renderedSummary,
    submitted,
    statusAfterSubmit,
    hiddenAfterSubmit,
    containerChildrenAfterUnmount,
  }}));
}})();
"""
    res = _run_node(script)

    assert res["initialAttrs"]["role"] == "alertdialog"
    assert res["initialAttrs"]["ariaModal"] == "true"
    assert res["initialAttrs"]["ariaLabelledby"] == "override-confirm-title"
    assert res["initialAttrs"]["ariaDescribedby"] == "override-confirm-desc"
    assert res["initialAttrs"]["hiddenWhenClosed"] is True
    assert res["hiddenWhenOpen"] is False
    assert res["statusAfterInvalidClick"] == "editing"
    assert res["statusAfterReview"] == "confirming"
    assert "south" in res["renderedSummary"]
    assert "60s" in res["renderedSummary"]
    assert "Emergency convoy priority" in res["renderedSummary"]
    assert res["submitted"] == [
        {
            "lane": "south",
            "durationSeconds": 60,
            "reason": "Emergency convoy priority",
        }
    ]
    assert res["statusAfterSubmit"] == "closed"
    assert res["hiddenAfterSubmit"] is True
    assert res["containerChildrenAfterUnmount"] == 0
