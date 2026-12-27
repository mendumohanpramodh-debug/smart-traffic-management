from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_dashboard_template_renders_violation_filters_pagination_and_drawer(admin_client):
    response = admin_client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    for element_id in (
        "violation-count",
        "violation-type-filter",
        "violation-lane-filter",
        "violation-clear-filters",
        "violations-range",
        "violations-prev",
        "violations-next",
        "evidence-drawer",
        "evidence-drawer-close",
        "evidence-image",
        "evidence-unavailable",
        "evidence-prev",
        "evidence-next",
    ):
        assert f'id="{element_id}"' in body, f"missing #{element_id} in index.html"

    assert '<th scope="col" class="col-action">Evidence</th>' in body
    assert 'role="dialog"' in body
    assert 'aria-modal="true"' in body
    assert 'aria-labelledby="evidence-drawer-title"' in body


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_violations_ui_formatting_filtering_pagination_and_evidence_drawer():
    app_js = ROOT / "dashboard" / "static" / "js" / "app.js"
    dashboard_js = ROOT / "dashboard" / "static" / "js" / "dashboard.js"

    harness = f"""
const fs = require("fs");
const vm = require("vm");

function makeElement(id, attrs = {{}}) {{
  const listeners = {{}};
  const attrMap = Object.assign({{}}, attrs);
  const el = {{
    id,
    value: attrMap.value || "",
    disabled: Boolean(attrMap.disabled),
    hidden: Boolean(attrMap.hidden),
    className: attrMap.className || "",
    textContent: attrMap.textContent || "",
    innerHTML: "",
    src: attrMap.src || "",
    alt: attrMap.alt || "",
    focused: false,
    dataset: Object.assign({{}}, attrMap.dataset || {{}}),
    style: {{}},
    children: [],
    classList: {{
      _set: new Set((attrMap.className || "").split(/\\s+/).filter(Boolean)),
      toggle(name, force) {{
        if (force) this._set.add(name);
        else this._set.delete(name);
      }},
      contains(name) {{
        return this._set.has(name);
      }},
    }},
    focus() {{
      this.focused = true;
      lastFocused = this;
    }},
    setAttribute(k, v) {{
      attrMap[k] = String(v);
      if (k === "src") this.src = String(v);
    }},
    getAttribute(k) {{
      return Object.prototype.hasOwnProperty.call(attrMap, k) ? attrMap[k] : null;
    }},
    hasAttribute(k) {{
      return Object.prototype.hasOwnProperty.call(attrMap, k);
    }},
    removeAttribute(k) {{
      delete attrMap[k];
      if (k === "src") this.src = "";
    }},
    addEventListener(type, fn) {{
      (listeners[type] = listeners[type] || []).push(fn);
    }},
    dispatch(type, eventObj) {{
      const ev = Object.assign({{ type, target: el, preventDefault() {{}} }}, eventObj || {{}});
      (listeners[type] || []).forEach((fn) => fn(ev));
    }},
    appendChild(child) {{
      this.children.push(child);
      return child;
    }},
    querySelector(sel) {{
      if (this._querySelector) return this._querySelector(sel);
      return makeElement("");
    }},
    querySelectorAll() {{
      return [];
    }},
  }};
  return el;
}}

let lastFocused = null;
const triggerBtn101 = makeElement("btn-101", {{ dataset: {{ violationId: "101" }} }});
const triggerBtn102 = makeElement("btn-102", {{ dataset: {{ violationId: "102" }} }});

const elements = {{
  "signal-grid": makeElement("signal-grid", {{ dataset: {{ lanes: JSON.stringify(["north", "south"]) }} }}),
  "status-dot": makeElement("status-dot"),
  "status-text": makeElement("status-text"),
  "density-bars": makeElement("density-bars"),
  "violations-body": makeElement("violations-body"),
  "violation-count": makeElement("violation-count"),
  "violation-type-filter": makeElement("violation-type-filter"),
  "violation-lane-filter": makeElement("violation-lane-filter"),
  "violation-clear-filters": makeElement("violation-clear-filters"),
  "violations-range": makeElement("violations-range"),
  "violations-prev": makeElement("violations-prev", {{ disabled: true }}),
  "violations-next": makeElement("violations-next", {{ disabled: true }}),
  "evidence-drawer-backdrop": makeElement("evidence-drawer-backdrop", {{ hidden: true }}),
  "evidence-drawer": makeElement("evidence-drawer", {{ hidden: true }}),
  "evidence-drawer-close": makeElement("evidence-drawer-close"),
  "evidence-image": makeElement("evidence-image", {{ hidden: true }}),
  "evidence-unavailable": makeElement("evidence-unavailable", {{ hidden: true }}),
  "evidence-time": makeElement("evidence-time"),
  "evidence-lane": makeElement("evidence-lane"),
  "evidence-type": makeElement("evidence-type"),
  "evidence-vehicle": makeElement("evidence-vehicle"),
  "evidence-confidence": makeElement("evidence-confidence"),
  "evidence-prev": makeElement("evidence-prev", {{ disabled: true }}),
  "evidence-next": makeElement("evidence-next", {{ disabled: true }}),
}};

elements["violations-body"]._querySelector = function (sel) {{
  if (sel.includes('data-violation-id="101"')) return triggerBtn101;
  if (sel.includes('data-violation-id="102"')) return triggerBtn102;
  return null;
}};

const fetchUrls = [];
const documentListeners = {{}};
const activeTimers = [];

const sandbox = {{
  console,
  Date,
  Math,
  JSON,
  Number,
  String,
  Boolean,
  Object,
  Array,
  isNaN,
  encodeURIComponent,
  setTimeout(fn, ms) {{
    activeTimers.push({{ fn, ms }});
    return activeTimers.length;
  }},
  clearTimeout() {{}},
  document: {{
    hidden: false,
    body: {{ dataset: {{ role: "operator" }} }},
    querySelector(sel) {{
      if (sel === 'meta[name="csrf-token"]') return {{ content: "csrf-test" }};
      return null;
    }},
    getElementById(id) {{ return elements[id] || null; }},
    createElement(tag) {{ return makeElement(tag); }},
    addEventListener(type, fn) {{
      (documentListeners[type] = documentListeners[type] || []).push(fn);
    }},
    dispatch(type, ev) {{
      (documentListeners[type] || []).forEach((fn) => fn(Object.assign({{ type, preventDefault() {{}} }}, ev || {{}})));
    }},
  }},
  fetch(url) {{
    fetchUrls.push(url);
    if (url.startsWith("/api/violations")) {{
      const isFiltered = url.includes("type=FOOTPATH") && url.includes("lane=south");
      const isPage2 = url.includes("offset=25");
      const payload = isFiltered
        ? {{
            total: 3,
            limit: 25,
            offset: 0,
            recent: [
              {{
                id: 102,
                ts: "2026-12-26T14:19:44Z",
                lane_id: "south",
                type: "FOOTPATH",
                vehicle_class: "motorcycle",
                confidence: 0.874,
                snapshot_url: null,
              }},
            ],
          }}
        : {{
            total: 64,
            limit: 25,
            offset: isPage2 ? 25 : 0,
            recent: [
              {{
                id: 101,
                ts: "2026-12-26T14:22:08Z",
                lane_id: "south",
                type: "RED_LIGHT",
                vehicle_class: "car",
                confidence: 0.92,
                snapshot_url: "/api/violations/101/snapshot",
              }},
              {{
                id: 102,
                ts: "2026-12-25T14:19:44Z",
                lane_id: "north",
                type: "FOOTPATH",
                vehicle_class: "motorcycle",
                confidence: 0.874,
                snapshot_url: null,
              }},
            ],
          }};
      return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve(payload) }});
    }}
    return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ worker: {{ running: true }} }}) }});
  }},
  window: {{ location: {{ pathname: "/", href: "/" }} }},
}};
sandbox.globalThis = sandbox;

(async () => {{
  vm.runInNewContext(fs.readFileSync({json.dumps(str(app_js))}, "utf8"), sandbox);
  vm.runInNewContext(fs.readFileSync({json.dumps(str(dashboard_js))}, "utf8"), sandbox);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  const out = {{}};
  out.dateTimeSample = sandbox.window.Traffic.dateTime("2026-12-26T14:22:08Z");
  out.dateTimeWithYear = sandbox.window.Traffic.dateTime("2026-12-26T14:22:08Z", {{ includeYear: true }});
  out.initialCount = elements["violation-count"].textContent;
  out.initialRange = elements["violations-range"].textContent;
  out.initialHtml = elements["violations-body"].innerHTML;
  out.prevDisabledInitial = elements["violations-prev"].disabled;
  out.nextDisabledInitial = elements["violations-next"].disabled;

  // Open evidence drawer on row 101 (has snapshot)
  elements["violations-body"].dispatch("click", {{ target: triggerBtn101 }});
  out.drawerHiddenAfterOpen = elements["evidence-drawer"].hidden;
  out.drawerImgSrc = elements["evidence-image"].src;
  out.drawerImgHidden = elements["evidence-image"].hidden;
  out.drawerUnavailableHidden = elements["evidence-unavailable"].hidden;
  out.drawerType = elements["evidence-type"].textContent;
  out.drawerConfidence = elements["evidence-confidence"].textContent;
  out.focusOnCloseBtn = lastFocused === elements["evidence-drawer-close"];

  // Step to next incident (row 102, missing snapshot)
  elements["evidence-next"].dispatch("click");
  out.afterNextImgHidden = elements["evidence-image"].hidden;
  out.afterNextUnavailableHidden = elements["evidence-unavailable"].hidden;
  out.afterNextType = elements["evidence-type"].textContent;
  out.afterNextConfidence = elements["evidence-confidence"].textContent;

  // Close with Escape and verify focus restored to row button 102
  sandbox.document.dispatch("keydown", {{ key: "Escape" }});
  out.drawerHiddenAfterEsc = elements["evidence-drawer"].hidden;
  out.focusRestoredId = lastFocused ? lastFocused.id : null;

  // Pagination: click Next -> offset=25
  elements["violations-next"].dispatch("click");
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.lastUrlAfterNext = fetchUrls.filter((u) => u.startsWith("/api/violations")).slice(-1)[0];

  // Filter by FOOTPATH + south -> offset resets to 0
  elements["violation-type-filter"].value = "FOOTPATH";
  elements["violation-type-filter"].dispatch("change");
  elements["violation-lane-filter"].value = "south";
  elements["violation-lane-filter"].dispatch("change");
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.filteredUrl = fetchUrls.filter((u) => u.startsWith("/api/violations")).slice(-1)[0];
  out.filteredCount = elements["violation-count"].textContent;

  // Re-open drawer on filtered row and run a 3s poll tick -> drawer stays open & filters preserved
  elements["violations-body"].dispatch("click", {{ target: triggerBtn102 }});
  const pollTimer = activeTimers.filter((t) => t.ms === 3000).slice(-1)[0];
  pollTimer.fn();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.pollUrlPreserved = fetchUrls.filter((u) => u.startsWith("/api/violations")).slice(-1)[0];
  out.drawerStillOpenAfterPoll = !elements["evidence-drawer"].hidden;

  console.log(JSON.stringify(out));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    result = json.loads(proc.stdout.strip())

    assert "2026" in result["dateTimeWithYear"]
    assert result["dateTimeSample"] != "—"
    assert result["initialCount"] == "64 matching"
    assert result["initialRange"] == "Showing 1–2 of 64"
    assert "Red light" in result["initialHtml"]
    assert "Footpath" in result["initialHtml"]
    assert "RED_LIGHT<" not in result["initialHtml"]
    assert "92%" in result["initialHtml"]
    assert "87%" in result["initialHtml"]
    assert "View photo" in result["initialHtml"]
    assert "Unavailable" in result["initialHtml"]
    assert result["prevDisabledInitial"] is True
    assert result["nextDisabledInitial"] is False

    assert result["drawerHiddenAfterOpen"] is False
    assert result["drawerImgSrc"] == "/api/violations/101/snapshot"
    assert result["drawerImgHidden"] is False
    assert result["drawerUnavailableHidden"] is True
    assert result["drawerType"] == "Red light"
    assert result["drawerConfidence"] == "92%"
    assert result["focusOnCloseBtn"] is True

    assert result["afterNextImgHidden"] is True
    assert result["afterNextUnavailableHidden"] is False
    assert result["afterNextType"] == "Footpath"
    assert result["afterNextConfidence"] == "87%"

    assert result["drawerHiddenAfterEsc"] is True
    assert result["focusRestoredId"] == "btn-102"

    assert "offset=25" in result["lastUrlAfterNext"]
    assert "type=FOOTPATH" in result["filteredUrl"]
    assert "lane=south" in result["filteredUrl"]
    assert "offset=" not in result["filteredUrl"]
    assert result["filteredCount"] == "3 matching"
    assert "type=FOOTPATH" in result["pollUrlPreserved"]
    assert "lane=south" in result["pollUrlPreserved"]
    assert result["drawerStillOpenAfterPoll"] is True
