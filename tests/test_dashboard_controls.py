from __future__ import annotations

import re
import shutil

import pytest

from tests._node_dom_harness import run_dashboard_harness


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
    elements_js = """{
      "signal-grid": makeElement("signal-grid", { dataset: { lanes: JSON.stringify(["north"]) } }),
      "status-dot": makeElement("status-dot", { className: "dot" }),
      "status-text": makeElement("status-text", { textContent: "connecting…" }),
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
      "toggle-live-updates": makeElement("toggle-live-updates", {
        textContent: "Pause live updates",
        "aria-pressed": "false",
      }),
      "live-badge": makeElement("live-badge", { className: "badge badge-live", textContent: "LIVE" }),
      "live-feed": makeElement("live-feed", {
        src: "/stream",
        alt: "Live traffic feed",
        dataset: { streamUrl: "/stream", snapshotUrl: "/snapshot.jpg" },
      }),
      "clear-emergency": makeElement("clear-emergency"),
      "clear-emergency-2": makeElement("clear-emergency-2"),
    }"""

    fetch_handler_js = """(url) => {
      if (url.startsWith("/api/stats")) {
        return {
          worker: { running: true, source: "demo.mp4" },
          detector: { name: "yolo11n" },
          fps: 12,
          vehicles_current_frame: statsVehicles,
          vehicles_total: 10,
          signal_changes: 2,
          signal: { north: { state: "GREEN", remaining: 15, demand: 2 } },
          green_lane: "north",
          phase: "GREEN",
          emergency: false,
          lane_counts: { north: statsVehicles },
          density_levels: { north: { level: "LIGHT" } },
          db: { violations: 0 },
          updated_at: "2026-01-01T00:00:00Z",
        };
      }
      if (url.startsWith("/api/violations")) return { recent: [] };
      if (url.startsWith("/api/audit")) return { recent: [] };
      return { status: "ok" };
    }"""

    script = """
    await flushMicrotasks();

    const out = {};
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
    await flushMicrotasks();
    out.visibilityPausedActiveIntervals = activeTimers.size;

    // Simulate /snapshot.jpg 404 onerror while paused
    elements["live-feed"].dispatch("error");
    out.errorFeedSrc = elements["live-feed"].src;
    out.errorFeedAlt = elements["live-feed"].alt;

    // Trigger operator override while paused
    statsVehicles = 7;
    attachedOverrideButtons[0].dispatch("click");
    await flushMicrotasks(8);
    out.overrideCurrentKpi = elements["kpi-current"].textContent;
    out.overrideStatusDot = elements["status-dot"].className;
    out.overrideStatusText = elements["status-text"].textContent;
    out.overrideActiveIntervals = activeTimers.size;

    // Resume
    const callsBeforeResume = fetchCalls.length;
    elements["toggle-live-updates"].dispatch("click");
    await flushMicrotasks();
    out.resumedAriaPressed = elements["toggle-live-updates"].getAttribute("aria-pressed");
    out.resumedFeedSrc = elements["live-feed"].src;
    out.resumedFeedAlt = elements["live-feed"].alt;
    out.resumedBadgeText = elements["live-badge"].textContent;
    out.resumedBadgeClass = elements["live-badge"].className;
    out.resumedIntervals = Array.from(activeTimers.values()).map((i) => i.ms).sort((a, b) => a - b);
    out.resumedImmediateUrls = fetchCalls.slice(callsBeforeResume).map((c) => c.url);
    out.resumedStatusDot = elements["status-dot"].className;
    out.resumedStatusText = elements["status-text"].textContent;

    return out;
    """

    result = run_dashboard_harness(
        script,
        role="admin",
        elements_js=elements_js,
        fetch_handler_js=fetch_handler_js,
        extra_setup_js="let statsVehicles = 3;",
    )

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
