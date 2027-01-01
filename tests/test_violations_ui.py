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
        "filter-status",
        "filter-type",
        "filter-lane",
        "filter-reset",
        "violations-page-info",
        "violations-prev",
        "violations-next",
        "review-drawer",
        "review-close",
        "review-snapshot-img",
        "review-snapshot-empty",
        "review-prev",
        "review-next",
    ):
        assert f'id="{element_id}"' in body, f"missing #{element_id} in index.html"

    assert 'role="dialog"' in body
    assert 'aria-modal="true"' in body
    assert 'aria-labelledby="review-drawer-title"' in body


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
      add(name) {{
        this._set.add(name);
      }},
      remove(name) {{
        this._set.delete(name);
      }},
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
const triggerBtn101 = makeElement("btn-101", {{ dataset: {{ id: "101" }} }});
const triggerBtn102 = makeElement("btn-102", {{ dataset: {{ id: "102" }} }});

const elements = {{
  "signal-grid": makeElement("signal-grid", {{ dataset: {{ lanes: JSON.stringify(["north", "south"]) }} }}),
  "status-dot": makeElement("status-dot"),
  "status-text": makeElement("status-text"),
  "density-bars": makeElement("density-bars"),
  "violations-body": makeElement("violations-body"),
  "violation-count": makeElement("violation-count"),
  "filter-status": makeElement("filter-status"),
  "filter-type": makeElement("filter-type"),
  "filter-lane": makeElement("filter-lane"),
  "filter-confidence": makeElement("filter-confidence"),
  "filter-from": makeElement("filter-from"),
  "filter-to": makeElement("filter-to"),
  "filter-reset": makeElement("filter-reset"),
  "violations-page-info": makeElement("violations-page-info"),
  "violations-prev": makeElement("violations-prev", {{ disabled: true }}),
  "violations-next": makeElement("violations-next", {{ disabled: true }}),
  "review-drawer": makeElement("review-drawer", {{ className: "drawer-backdrop hidden" }}),
  "review-drawer-title": makeElement("review-drawer-title"),
  "review-close": makeElement("review-close"),
  "review-snapshot-img": makeElement("review-snapshot-img", {{ className: "hidden" }}),
  "review-snapshot-empty": makeElement("review-snapshot-empty"),
  "review-meta-id": makeElement("review-meta-id"),
  "review-meta-status": makeElement("review-meta-status"),
  "review-meta-time": makeElement("review-meta-time"),
  "review-meta-lane": makeElement("review-meta-lane"),
  "review-meta-type": makeElement("review-meta-type"),
  "review-meta-vehicle": makeElement("review-meta-vehicle"),
  "review-meta-confidence": makeElement("review-meta-confidence"),
  "review-meta-reviewer": makeElement("review-meta-reviewer"),
  "review-prev": makeElement("review-prev", {{ disabled: true }}),
  "review-next": makeElement("review-next", {{ disabled: true }}),
}};

elements["violations-body"]._querySelector = function (sel) {{
  if (sel.includes('data-id="101"')) return triggerBtn101;
  if (sel.includes('data-id="102"')) return triggerBtn102;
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
  Set,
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
                status: "pending",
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
                status: "pending",
                snapshot_url: "/api/violations/101/snapshot",
              }},
              {{
                id: 102,
                ts: "2026-12-25T14:19:44Z",
                lane_id: "north",
                type: "FOOTPATH",
                vehicle_class: "motorcycle",
                confidence: 0.874,
                status: "pending",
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
  out.initialRange = elements["violations-page-info"].textContent;
  out.initialHtml = elements["violations-body"].innerHTML;
  out.prevDisabledInitial = elements["violations-prev"].disabled;
  out.nextDisabledInitial = elements["violations-next"].disabled;

  // Open review drawer on row 101 (has snapshot)
  elements["violations-body"].dispatch("click", {{ target: triggerBtn101 }});
  out.drawerHiddenAfterOpen = elements["review-drawer"].classList.contains("hidden");
  out.drawerImgSrc = elements["review-snapshot-img"].src;
  out.drawerImgHidden = elements["review-snapshot-img"].classList.contains("hidden");
  out.drawerUnavailableHidden = elements["review-snapshot-empty"].classList.contains("hidden");
  out.drawerType = elements["review-meta-type"].textContent;
  out.drawerConfidence = elements["review-meta-confidence"].textContent;
  out.focusOnCloseBtn = lastFocused === elements["review-close"];

  // Step to next incident (row 102, missing snapshot)
  elements["review-next"].dispatch("click");
  out.afterNextImgHidden = elements["review-snapshot-img"].classList.contains("hidden");
  out.afterNextUnavailableHidden = elements["review-snapshot-empty"].classList.contains("hidden");
  out.afterNextType = elements["review-meta-type"].textContent;
  out.afterNextConfidence = elements["review-meta-confidence"].textContent;

  // Close with Escape and verify focus restored to row button 102
  sandbox.document.dispatch("keydown", {{ key: "Escape" }});
  out.drawerHiddenAfterEsc = elements["review-drawer"].classList.contains("hidden");
  out.focusRestoredId = lastFocused ? lastFocused.id : null;

  // Pagination: click Next -> offset=25
  elements["violations-next"].dispatch("click");
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.lastUrlAfterNext = fetchUrls.filter((u) => u.startsWith("/api/violations")).slice(-1)[0];

  // Filter by FOOTPATH + south -> offset resets to 0
  elements["filter-type"].value = "FOOTPATH";
  elements["filter-type"].dispatch("change");
  elements["filter-lane"].value = "south";
  elements["filter-lane"].dispatch("change");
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
  out.drawerStillOpenAfterPoll = !elements["review-drawer"].classList.contains("hidden");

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
    assert result["initialCount"] == "64"
    assert result["initialRange"] == "Showing 1–2 of 64"
    assert "Red light" in result["initialHtml"]
    assert "Footpath" in result["initialHtml"]
    assert "RED_LIGHT<" not in result["initialHtml"]
    assert "92%" in result["initialHtml"]
    assert "87%" in result["initialHtml"]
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
    assert "offset=0" in result["filteredUrl"]
    assert result["filteredCount"] == "3"
    assert "type=FOOTPATH" in result["pollUrlPreserved"]
    assert "lane=south" in result["pollUrlPreserved"]
    assert result["drawerStillOpenAfterPoll"] is True
