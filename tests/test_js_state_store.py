"""Unit tests for dashboard/static/js/state_store.js executed via Node.js.

Zero dependency on cv2, PyYAML, or YOLO weights.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE_JS = ROOT / "dashboard" / "static" / "js" / "state_store.js"


def _run_node(script: str) -> dict:
    """Execute a Node.js snippet with STORE_JS passed as process.argv[1]."""
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js binary is required to run JS unit tests"
    proc = subprocess.run(
        [node_bin, "-e", script, str(STORE_JS)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Node script failed (exit={proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    output = proc.stdout.strip()
    return json.loads(output) if output else {}


def test_static_csp_compliance():
    """Verify strict CSP compliance and zero external/CDN dependencies."""
    assert STORE_JS.is_file(), f"Missing {STORE_JS}"
    source = STORE_JS.read_text(encoding="utf-8")

    assert "'use strict'" in source, "state_store.js must enable strict mode"
    assert "TrafficStateStore" in source, "Must expose window.TrafficStateStore"
    assert "module.exports" in source, "Must support CommonJS module.exports"

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\b", "new Function is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden under strict CSP"),
        (r"\bouterHTML\b", "outerHTML is forbidden under strict CSP"),
        (r"\binsertAdjacentHTML\b", "insertAdjacentHTML is forbidden under strict CSP"),
        (r"\bdocument\.write\b", "document.write is forbidden under strict CSP"),
        (r"http://", "External http:// URLs are forbidden"),
        (r"https://", "External https:// URLs are forbidden"),
        (r"<(?:script|div|span|img|iframe)\b", "Inline HTML strings are forbidden"),
    ]
    for pattern, reason in forbidden_patterns:
        assert re.search(pattern, source, flags=re.IGNORECASE) is None, reason


def test_dual_exports_commonjs_and_browser_vm():
    """Verify state_store.js works both via CommonJS require() and browser window global in vm."""
    result = _run_node(
        """
        const fs = require('fs');
        const vm = require('vm');
        const storePath = process.argv[1];

        // 1. CommonJS require
        const cjsApi = require(storePath);

        // 2. Browser-like vm context (no module/exports)
        const code = fs.readFileSync(storePath, 'utf8');
        const sandbox = { window: {}, Date, Object, Array, TypeError, isNaN, isFinite };
        vm.runInNewContext(code, sandbox);
        const browserApi = sandbox.window.TrafficStateStore;

        const s1 = cjsApi.createStateStore();
        const s2 = browserApi.createStateStore({ intersectionId: 'vm-site' });

        console.log(JSON.stringify({
          cjsHasCreate: typeof cjsApi.createStateStore === 'function',
          browserHasCreate: typeof browserApi.createStateStore === 'function',
          s1Intersection: s1.getState().intersectionId,
          s2Intersection: s2.getState().intersectionId,
          maxAlerts: browserApi.MAX_ALERTS,
        }));
        """
    )
    assert result == {
        "cjsHasCreate": True,
        "browserHasCreate": True,
        "s1Intersection": "default",
        "s2Intersection": "vm-site",
        "maxAlerts": 50,
    }


def test_initial_state_schema_and_merge():
    """Verify default telemetry schema and clean merge with optional initialState."""
    result = _run_node(
        """
        const { createStateStore } = require(process.argv[1]);

        const defaultStore = createStateStore();
        const customInput = {
          intersectionId: 'intersection-north',
          lanes: { north: { count: 4, density: 'LOW' } },
          signal: { phase: 'GREEN', activeLane: 'north' },
          fps: 24.5,
        };
        const customStore = createStateStore(customInput);

        // Mutate original input after creation to verify isolation
        customInput.lanes.north.count = 999;
        customInput.signal.phase = 'MUTATED';

        console.log(JSON.stringify({
          defaultState: defaultStore.getState(),
          customState: customStore.getState(),
        }));
        """
    )
    assert result["defaultState"] == {
        "connection": "connecting",
        "intersectionId": "default",
        "lanes": {},
        "signal": {
            "activeLane": None,
            "phase": "RED",
            "remainingSeconds": 0,
            "emergency": False,
        },
        "alerts": [],
        "fps": 0,
        "lastUpdated": None,
    }
    assert result["customState"] == {
        "connection": "connecting",
        "intersectionId": "intersection-north",
        "lanes": {"north": {"count": 4, "density": "LOW"}},
        "signal": {
            "activeLane": "north",
            "phase": "GREEN",
            "remainingSeconds": 0,
            "emergency": False,
        },
        "alerts": [],
        "fps": 24.5,
        "lastUpdated": None,
    }


def test_get_state_immutability():
    """Mutating snapshots returned by getState() must never mutate internal store state."""
    result = _run_node(
        """
        const { createStateStore } = require(process.argv[1]);
        const store = createStateStore({
          lanes: { east: { count: 2 } },
          alerts: [{ id: 'a1', message: 'initial', level: 'info' }],
        });

        const snap = store.getState();
        snap.connection = 'hacked';
        snap.signal.phase = 'GREEN';
        snap.signal.emergency = true;
        snap.lanes.east.count = 999;
        snap.lanes.west = { count: 50 };
        snap.alerts.push({ id: 'a2', message: 'injected' });
        snap.alerts[0].message = 'tampered';

        console.log(JSON.stringify(store.getState()));
        """
    )
    assert result["connection"] == "connecting"
    assert result["signal"]["phase"] == "RED"
    assert result["signal"]["emergency"] is False
    assert result["lanes"] == {"east": {"count": 2}}
    assert result["alerts"] == [{"id": "a1", "message": "initial", "level": "info"}]


def test_set_state_object_updater_and_deduplication():
    """Verify setState supports partial objects, updater functions, and skips no-op updates."""
    result = _run_node(
        """
        const { createStateStore } = require(process.argv[1]);
        const store = createStateStore();
        const notifications = [];

        store.subscribe((next, prev) => {
          notifications.push({ prevFps: prev.fps, nextFps: next.fps, phase: next.signal.phase });
        });

        // Object patch
        store.setState({ fps: 15 });
        // Identical patch -> must NOT notify
        store.setState({ fps: 15 });
        // Updater function (also verify mutating prevState argument does not corrupt store)
        store.setState((prev) => {
          prev.connection = 'corrupted';
          return { fps: prev.fps + 10, signal: { phase: 'GREEN' } };
        });
        // Updater returning identical values -> must NOT notify
        store.setState((prev) => ({ fps: prev.fps, signal: { phase: 'GREEN' } }));
        // Null/undefined patch -> no-op
        store.setState(null);
        store.setState(() => undefined);

        console.log(JSON.stringify({
          notifications,
          finalState: store.getState(),
        }));
        """
    )
    assert result["notifications"] == [
        {"prevFps": 0, "nextFps": 15, "phase": "RED"},
        {"prevFps": 15, "nextFps": 25, "phase": "GREEN"},
    ]
    assert result["finalState"]["connection"] == "connecting"
    assert result["finalState"]["fps"] == 25
    assert result["finalState"]["signal"] == {
        "activeLane": None,
        "phase": "GREEN",
        "remainingSeconds": 0,
        "emergency": False,
    }


def test_subscribe_and_idempotent_unsubscribe():
    """Verify subscribe notifications and idempotent unsubscribe behavior."""
    result = _run_node(
        """
        const { createStateStore } = require(process.argv[1]);
        const store = createStateStore();
        const logA = [];
        const logB = [];

        const unsubA = store.subscribe((state) => {
          logA.push(state.fps);
          if (state.fps === 10) {
            unsubA();
          }
        });
        const unsubB = store.subscribe((state) => {
          logB.push(state.fps);
        });

        store.setState({ fps: 10 });
        // Calling unsubscribe multiple times must be idempotent and safe
        unsubA();
        unsubA();

        store.setState({ fps: 20 });
        unsubB();
        unsubB();
        store.setState({ fps: 30 });

        console.log(JSON.stringify({ logA, logB, finalFps: store.getState().fps }));
        """
    )
    assert result == {
        "logA": [10],
        "logB": [10, 20],
        "finalFps": 30,
    }


def test_select_deduplication_and_unsubscribe():
    """Verify select fires only when selected slice changes (primitive and nested)."""
    result = _run_node(
        """
        const { createStateStore } = require(process.argv[1]);
        const store = createStateStore();
        const phaseEvents = [];
        const laneEvents = [];

        const unsubPhase = store.select(
          (s) => s.signal.phase,
          (nextVal, prevVal) => phaseEvents.push({ prev: prevVal, next: nextVal })
        );
        const unsubLanes = store.select(
          (s) => s.lanes,
          (nextVal) => laneEvents.push(nextVal)
        );

        // Unrelated updates must not trigger phase or lane selectors
        store.setState({ fps: 12 });
        store.setState({ connection: 'connected' });

        // Update lanes with new value -> triggers laneEvents once
        store.setState({ lanes: { north: { count: 3 } } });
        // Update lanes with structurally identical clone -> must NOT re-trigger
        store.setState({ lanes: { north: { count: 3 } }, fps: 14 });

        // Update signal.phase -> triggers phaseEvents
        store.setState({ signal: { phase: 'GREEN' } });
        // Update signal.remainingSeconds only -> phase unchanged, must NOT trigger phaseEvents
        store.setState({ signal: { remainingSeconds: 25 } });

        // Unsubscribe phase selector (idempotent)
        unsubPhase();
        unsubPhase();
        store.setState({ signal: { phase: 'YELLOW' } });
        unsubLanes();

        console.log(JSON.stringify({ phaseEvents, laneEvents }));
        """
    )
    assert result["phaseEvents"] == [{"prev": "RED", "next": "GREEN"}]
    assert result["laneEvents"] == [{"north": {"count": 3}}]


def test_dispatch_all_actions_and_alert_ring_buffer():
    """Verify all built-in dispatch actions and the 50-item alerts ring buffer cap."""
    result = _run_node(
        """
        const { createStateStore, ACTIONS, MAX_ALERTS } = require(process.argv[1]);
        const store = createStateStore({ intersectionId: 'initial-site' });

        // 1. CONNECTION_STATUS
        store.dispatch({ type: ACTIONS.CONNECTION_STATUS, payload: 'connected' });
        const afterConnect = store.getState().connection;
        store.dispatch({ type: ACTIONS.CONNECTION_STATUS, payload: { status: 'degraded' } });
        const afterDegraded = store.getState().connection;

        // 2. SET_INTERSECTION
        store.dispatch({ type: ACTIONS.SET_INTERSECTION, payload: 'site-42' });
        const afterSite = store.getState().intersectionId;

        // 3. TELEMETRY_UPDATE
        store.dispatch({
          type: ACTIONS.TELEMETRY_UPDATE,
          payload: {
            lanes: { north: { count: 7 }, south: { count: 2 } },
            signal: { activeLane: 'north', phase: 'GREEN', remainingSeconds: 18, emergency: true },
            fps: 29.8,
            lastUpdated: '2026-01-01T00:00:00Z',
          },
        });
        const afterTelemetry = store.getState();

        // 4. ADD_ALERT ring buffer cap at 50
        for (let i = 1; i <= 65; i += 1) {
          store.dispatch({
            type: ACTIONS.ADD_ALERT,
            payload: { id: 'al-' + i, message: 'Alert #' + i, level: 'warning' },
          });
        }
        const alertsAfter65 = store.getState().alerts;

        // 5. DISMISS_ALERT (existing id and non-existent id)
        let notifyCount = 0;
        const unsub = store.subscribe(() => { notifyCount += 1; });
        store.dispatch({ type: ACTIONS.DISMISS_ALERT, payload: 'al-65' });
        const countAfterDismiss = store.getState().alerts.length;
        store.dispatch({ type: ACTIONS.DISMISS_ALERT, payload: 'non-existent' });
        // Unknown action -> safe no-op
        store.dispatch({ type: 'UNKNOWN_ACTION', payload: { foo: 'bar' } });
        unsub();

        // 6. RESET
        store.dispatch({ type: ACTIONS.RESET });
        const afterReset = store.getState();

        console.log(JSON.stringify({
          maxAlerts: MAX_ALERTS,
          afterConnect,
          afterDegraded,
          afterSite,
          afterTelemetry,
          alertsLength: alertsAfter65.length,
          firstAlertId: alertsAfter65[0].id,
          lastAlertId: alertsAfter65[alertsAfter65.length - 1].id,
          countAfterDismiss,
          notifyCount,
          afterReset,
        }));
        """
    )
    assert result["maxAlerts"] == 50
    assert result["afterConnect"] == "connected"
    assert result["afterDegraded"] == "degraded"
    assert result["afterSite"] == "site-42"
    assert result["afterTelemetry"]["lanes"] == {"north": {"count": 7}, "south": {"count": 2}}
    assert result["afterTelemetry"]["signal"] == {
        "activeLane": "north",
        "phase": "GREEN",
        "remainingSeconds": 18,
        "emergency": True,
    }
    assert result["afterTelemetry"]["fps"] == 29.8
    assert result["afterTelemetry"]["lastUpdated"] == "2026-01-01T00:00:00Z"

    # Ring buffer retained alerts 16..65 (50 newest)
    assert result["alertsLength"] == 50
    assert result["firstAlertId"] == "al-16"
    assert result["lastAlertId"] == "al-65"

    # Dismiss removed al-65 once; unknown id and unknown action did not notify
    assert result["countAfterDismiss"] == 49
    assert result["notifyCount"] == 1

    # Reset restored baseline state (with initial intersectionId)
    assert result["afterReset"] == {
        "connection": "connecting",
        "intersectionId": "initial-site",
        "lanes": {},
        "signal": {
            "activeLane": None,
            "phase": "RED",
            "remainingSeconds": 0,
            "emergency": False,
        },
        "alerts": [],
        "fps": 0,
        "lastUpdated": None,
    }


def test_subscriber_error_isolation():
    """A throwing subscriber or selector must never prevent other subscribers from running."""
    result = _run_node(
        """
        const { createStateStore, ACTIONS } = require(process.argv[1]);
        const store = createStateStore();
        const received = [];

        store.subscribe(() => {
          throw new Error('boom from subscriber 1');
        });
        store.select(
          () => {
            throw new Error('boom from selector');
          },
          () => {
            received.push('should-not-run');
          }
        );
        store.select(
          (s) => s.fps,
          () => {
            throw new Error('boom from select listener');
          }
        );
        store.subscribe((state) => {
          received.push('sub2:' + state.fps + ':' + state.connection);
        });
        store.select(
          (s) => s.connection,
          (conn) => {
            received.push('sel:' + conn);
          }
        );

        store.setState({ fps: 30 });
        store.dispatch({ type: ACTIONS.CONNECTION_STATUS, payload: 'connected' });

        console.log(JSON.stringify({ received, state: store.getState() }));
        """
    )
    assert result["received"] == [
        "sub2:30:connecting",
        "sub2:30:connected",
        "sel:connected",
    ]
    assert result["state"]["fps"] == 30
    assert result["state"]["connection"] == "connected"
