from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_dashboard_renders_pause_toggle_and_feed_attributes(admin_client):
    response = admin_client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    button_match = re.search(
        r'<button\b[^>]*\bid="toggle-live-updates"[^>]*>Pause live updates</button>',
        body,
    )
    assert button_match, "missing #toggle-live-updates button in dashboard statusbar"
    button_tag = button_match.group(0)
    assert 'type="button"' in button_tag
    assert 'aria-pressed="false"' in button_tag

    assert 'id="live-badge"' in body
    feed_match = re.search(r'<img\b[^>]*\bid="live-feed"[^>]*>', body)
    assert feed_match, "missing #live-feed image element"
    feed_tag = feed_match.group(0)
    assert 'src="/stream"' in feed_tag
    assert 'data-stream-url="/stream"' in feed_tag
    assert 'data-snapshot-url="/snapshot.jpg"' in feed_tag


def test_stylesheet_includes_reduced_motion_and_paused_styles(admin_client):
    response = admin_client.get("/static/css/style.css")
    assert response.status_code == 200
    css = response.get_data(as_text=True)

    assert ".dot.paused" in css
    assert ".badge-paused" in css
    assert ".btn:focus-visible" in css
    assert '.btn[aria-pressed="true"]' in css

    rm_match = re.search(
        r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{([\s\S]*)\}\s*$",
        css,
    )
    assert rm_match, "missing @media (prefers-reduced-motion: reduce) block"
    rm_block = rm_match.group(1)
    assert ".dot.live" in rm_block
    assert "animation: none" in rm_block
    for selector in (".density-fill", ".btn", ".progress-bar"):
        assert selector in rm_block
    assert "transition: none" in rm_block


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_dashboard_js_pause_toggle_stops_polling_and_swaps_stream():
    dashboard_js = ROOT / "dashboard" / "static" / "js" / "dashboard.js"
    harness = f"""
const fs = require("fs");
const vm = require("vm");

function makeElement(id, attrs = {{}}) {{
  const listeners = {{}};
  const attrMap = Object.assign({{}}, attrs);
  const el = {{
    id,
    className: attrMap.className || "",
    textContent: attrMap.textContent || "",
    innerHTML: "",
    src: attrMap.src || "",
    alt: attrMap.alt || "",
    dataset: Object.assign({{}}, attrMap.dataset || {{}}),
    style: {{}},
    children: [],
    classList: {{
      _set: new Set(),
      toggle(name, force) {{
        if (force) this._set.add(name);
        else this._set.delete(name);
      }},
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
    dispatch(type) {{
      (listeners[type] || []).forEach((fn) => fn({{ type, target: el }}));
    }},
    appendChild(child) {{
      this.children.push(child);
      return child;
    }},
    querySelector(sel) {{
      if (sel === ".signal-state") return (this._state = this._state || makeElement(""));
      if (sel === ".signal-timer") return (this._timer = this._timer || makeElement(""));
      if (sel === ".demand") return (this._demand = this._demand || makeElement(""));
      if (sel === ".phase") return (this._phase = this._phase || makeElement(""));
      if (sel === ".density-track") return (this._densityTrack = this._densityTrack || makeElement(""));
      if (sel === ".density-fill") return (this._densityFill = this._densityFill || makeElement(""));
      if (sel === ".density-value") return (this._densityValue = this._densityValue || makeElement(""));
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === ".override") {{
        return this._overrideButtons || [];
      }}
      return [];
    }},
  }};
  return el;
}}

const elements = {{
  "signal-grid": makeElement("signal-grid", {{ dataset: {{ lanes: JSON.stringify(["north"]) }} }}),
  "status-dot": makeElement("status-dot", {{ className: "dot" }}),
  "status-text": makeElement("status-text", {{ textContent: "connecting…" }}),
  "detector-name": makeElement("detector-name"),
  "worker-source": makeElement("worker-source"),
  "updated-at": makeElement("updated-at"),
  "kpi-fps": makeElement("kpi-fps"),
  "kpi-current": makeElement("kpi-current"),
  "kpi-unique": makeElement("kpi-unique"),
  "kpi-violations": makeElement("kpi-violations"),
  "kpi-signals": makeElement("kpi-signals"),
  "phase-label": makeElement("phase-label"),
  "green-lane": makeElement("green-lane"),
  "emergency-label": makeElement("emergency-label"),
  "db-events": makeElement("db-events"),
  "video-vehicles": makeElement("video-vehicles"),
  "video-phase": makeElement("video-phase"),
  "density-bars": makeElement("density-bars"),
  "violations-body": makeElement("violations-body"),
  "violation-count": makeElement("violation-count"),
  "emergency-banner": makeElement("emergency-banner"),
  "emergency-text": makeElement("emergency-text"),
  "audit-body": makeElement("audit-body"),
  "toggle-live-updates": makeElement("toggle-live-updates", {{
    textContent: "Pause live updates",
    "aria-pressed": "false",
  }}),
  "live-badge": makeElement("live-badge", {{ className: "badge badge-live", textContent: "LIVE" }}),
  "live-feed": makeElement("live-feed", {{
    src: "/stream",
    alt: "Live traffic feed",
    dataset: {{ streamUrl: "/stream", snapshotUrl: "/snapshot.jpg" }},
  }}),
  "clear-emergency": makeElement("clear-emergency"),
  "clear-emergency-2": makeElement("clear-emergency-2"),
}};

const overrideBtn = makeElement("override-north", {{ dataset: {{ lane: "north" }} }});
elements["signal-grid"]._overrideButtons = [overrideBtn];

const activeTimers = new Map();
let nextTimerId = 1;
const clearedIds = [];
const fetchCalls = [];
const documentListeners = {{}};
let statsVehicles = 3;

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
  setTimeout(fn, ms) {{
    const id = nextTimerId++;
    activeTimers.set(id, {{ fn, ms }});
    return id;
  }},
  clearTimeout(id) {{
    clearedIds.push(id);
    activeTimers.delete(id);
  }},
  setInterval(fn, ms) {{
    const id = nextTimerId++;
    activeTimers.set(id, {{ fn, ms }});
    return id;
  }},
  clearInterval(id) {{
    clearedIds.push(id);
    activeTimers.delete(id);
  }},
  document: {{
    hidden: false,
    body: {{ dataset: {{ role: "admin" }} }},
    getElementById(id) {{ return elements[id] || null; }},
    createElement(tag) {{ return makeElement(tag); }},
    addEventListener(type, fn) {{
      (documentListeners[type] = documentListeners[type] || []).push(fn);
    }},
    dispatch(type) {{
      (documentListeners[type] || []).forEach((fn) => fn({{ type }}));
    }},
  }},
  window: {{
    Traffic: {{
      esc(v) {{ return String(v == null ? "" : v); }},
      time(v) {{ return v || "—"; }},
      announce() {{}},
      setMeterValue(trackEl, fillEl, value, max, valueText) {{
        const safeMax = Number(max) > 0 ? Number(max) : 100;
        const numericValue = Number(value);
        const safeValue = Number.isFinite(numericValue) ? Math.max(0, numericValue) : 0;
        const pct = Math.min(100, Math.max(0, (safeValue / safeMax) * 100));
        if (fillEl && fillEl.style) {{
          fillEl.style.width = pct + "%";
        }}
        if (trackEl) {{
          if (!trackEl.hasAttribute("aria-valuemin")) {{
            trackEl.setAttribute("aria-valuemin", "0");
          }}
          trackEl.setAttribute("aria-valuemax", String(safeMax));
          trackEl.setAttribute("aria-valuenow", String(safeValue));
          trackEl.setAttribute(
            "aria-valuetext",
            valueText != null ? String(valueText) : Math.round(pct) + "%"
          );
        }}
      }},
      async fetchJSON(url, opts) {{
        fetchCalls.push({{ url, method: (opts && opts.method) || "GET" }});
        if (url.startsWith("/api/stats")) {{
          return {{
            worker: {{ running: true, source: "demo.mp4" }},
            detector: {{ name: "yolo11n" }},
            fps: 12,
            vehicles_current_frame: statsVehicles,
            vehicles_total: 10,
            signal_changes: 2,
            signal: {{ north: {{ state: "GREEN", remaining: 15, demand: 2 }} }},
            green_lane: "north",
            phase: "GREEN",
            emergency: false,
            lane_counts: {{ north: statsVehicles }},
            density_levels: {{ north: {{ level: "LIGHT" }} }},
            db: {{ violations: 0 }},
            updated_at: "2026-01-01T00:00:00Z",
          }};
        }}
        if (url.startsWith("/api/violations")) return {{ recent: [] }};
        if (url.startsWith("/api/audit")) return {{ recent: [] }};
        return {{ status: "ok" }};
      }},
    }},
  }},
}};

const code = fs.readFileSync({json.dumps(str(dashboard_js))}, "utf8");

(async () => {{
  vm.runInNewContext(code, sandbox);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  const out = {{}};
  out.initialIntervals = Array.from(activeTimers.values()).map((i) => i.ms).sort((a, b) => a - b);
  out.initialStatusDot = elements["status-dot"].className;
  out.initialStatusText = elements["status-text"].textContent;

  // Pause
  elements["toggle-live-updates"].dispatch("click");
  out.pausedAriaPressed = elements["toggle-live-updates"].getAttribute("aria-pressed");
  out.pausedLabel = elements["toggle-live-updates"].textContent;
  out.pausedActiveIntervals = activeTimers.size;
  out.pausedClearedCount = clearedIds.length;
  out.pausedStatusDot = elements["status-dot"].className;
  out.pausedStatusText = elements["status-text"].textContent;
  out.pausedBadgeText = elements["live-badge"].textContent;
  out.pausedBadgeClass = elements["live-badge"].className;
  out.pausedFeedSrc = elements["live-feed"].src;

  // Switching tab visibility while paused must not restart polling
  sandbox.document.hidden = true;
  sandbox.document.dispatch("visibilitychange");
  sandbox.document.hidden = false;
  sandbox.document.dispatch("visibilitychange");
  await new Promise((r) => setImmediate(r));
  out.visibilityPausedActiveIntervals = activeTimers.size;

  // Simulate /snapshot.jpg 404 onerror while paused
  elements["live-feed"].dispatch("error");
  out.errorFeedSrc = elements["live-feed"].src;
  out.errorFeedAlt = elements["live-feed"].alt;

  // Trigger operator override while paused
  statsVehicles = 7;
  overrideBtn.dispatch("click");
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.overrideCurrentKpi = elements["kpi-current"].textContent;
  out.overrideStatusDot = elements["status-dot"].className;
  out.overrideStatusText = elements["status-text"].textContent;
  out.overrideActiveIntervals = activeTimers.size;

  // Resume
  const callsBeforeResume = fetchCalls.length;
  elements["toggle-live-updates"].dispatch("click");
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.resumedAriaPressed = elements["toggle-live-updates"].getAttribute("aria-pressed");
  out.resumedFeedSrc = elements["live-feed"].src;
  out.resumedFeedAlt = elements["live-feed"].alt;
  out.resumedBadgeText = elements["live-badge"].textContent;
  out.resumedBadgeClass = elements["live-badge"].className;
  out.resumedIntervals = Array.from(activeTimers.values()).map((i) => i.ms).sort((a, b) => a - b);
  out.resumedImmediateUrls = fetchCalls.slice(callsBeforeResume).map((c) => c.url);
  out.resumedStatusDot = elements["status-dot"].className;
  out.resumedStatusText = elements["status-text"].textContent;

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

    assert result["initialIntervals"] == [1000, 3000, 5000]
    assert result["initialStatusDot"] == "dot live"
    assert result["initialStatusText"] == "live"

    assert result["pausedAriaPressed"] == "true"
    assert result["pausedLabel"] == "Pause live updates"
    assert result["pausedActiveIntervals"] == 0
    assert result["pausedClearedCount"] == 3
    assert result["visibilityPausedActiveIntervals"] == 0
    assert result["pausedStatusDot"] == "dot paused"
    assert result["pausedStatusText"] == "paused"
    assert result["pausedBadgeText"] == "PAUSED"
    assert result["pausedBadgeClass"] == "badge badge-paused"
    assert re.match(r"^/snapshot\.jpg\?t=\d+$", result["pausedFeedSrc"])

    assert result["errorFeedSrc"] == ""
    assert "paused" in result["errorFeedAlt"].lower()

    assert result["overrideCurrentKpi"] == 7
    assert result["overrideStatusDot"] == "dot paused"
    assert result["overrideStatusText"] == "paused"
    assert result["overrideActiveIntervals"] == 0

    assert result["resumedAriaPressed"] == "false"
    assert result["resumedFeedSrc"] == "/stream"
    assert result["resumedFeedAlt"] == "Live traffic feed"
    assert result["resumedBadgeText"] == "LIVE"
    assert result["resumedBadgeClass"] == "badge badge-live"
    assert result["resumedIntervals"] == [1000, 3000, 5000]
    assert set(result["resumedImmediateUrls"]) >= {
        "/api/stats?compact=1",
        "/api/violations?compact=1",
        "/api/audit?limit=30",
    }
    assert result["resumedStatusDot"] == "dot live"
    assert result["resumedStatusText"] == "live"
