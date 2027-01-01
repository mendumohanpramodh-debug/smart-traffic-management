"""Unit and static-CSP tests for dashboard/static/js/notification_prefs.js.

Executed via Node.js ``subprocess`` + ``vm`` with zero dependency on ``cv2``,
``PyYAML``, or YOLO weights.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_FILE = ROOT / "dashboard" / "static" / "js" / "notification_prefs.js"

NODE_BIN = shutil.which("node")


def _run_node_vm(script_body: str, *, use_window: bool = False) -> dict:
    """Load notification_prefs.js inside a Node.js vm context and run script_body."""
    if not NODE_BIN:
        pytest.skip("node binary is not available on PATH")

    harness = r"""
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.env.JS_FILE_PATH, 'utf8');
const useWindow = process.env.USE_WINDOW === '1';

const sandbox = {
  console,
  Date,
  Math,
  Number,
  Object,
  Array,
  JSON,
  Boolean,
  String,
};

if (useWindow) {
  sandbox.window = {};
} else {
  sandbox.module = { exports: {} };
  sandbox.exports = sandbox.module.exports;
}

vm.runInNewContext(source, sandbox, { filename: 'notification_prefs.js' });
const api = useWindow ? sandbox.window.TrafficNotificationPrefs : sandbox.module.exports;

const result = (function (api, sandbox) {
""" + script_body + r"""
})(api, sandbox);

process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        [NODE_BIN, "-e", harness],
        capture_output=True,
        text=True,
        check=False,
        env={
            "JS_FILE_PATH": str(JS_FILE),
            "USE_WINDOW": "1" if use_window else "0",
        },
        timeout=15,
    )
    assert proc.returncode == 0, f"Node vm failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_exports_work_in_both_window_and_commonjs_vm():
    expected_keys = sorted(
        [
            "DEFAULT_PREFS",
            "DEFAULT_STORAGE_KEY",
            "SEVERITIES",
            "CHIME_PROFILES",
            "cloneDefaultPrefs",
            "normalizePrefs",
            "isInQuietHours",
            "shouldNotify",
            "createNotificationPrefsStore",
            "playAlertChime",
        ]
    )
    cjs = _run_node_vm(
        "return { keys: Object.keys(api).sort(), defaults: api.DEFAULT_PREFS };",
        use_window=False,
    )
    win = _run_node_vm(
        "return { keys: Object.keys(api).sort(), defaults: api.DEFAULT_PREFS };",
        use_window=True,
    )
    assert cjs["keys"] == expected_keys
    assert win["keys"] == expected_keys
    assert cjs["defaults"] == {
        "soundEnabled": False,
        "volume": 0.5,
        "severities": {
            "info": False,
            "warning": True,
            "high": True,
            "critical": True,
        },
        "quietHours": {
            "enabled": False,
            "startHour": 22,
            "endHour": 6,
        },
        "desktopNotifications": False,
    }
    assert win["defaults"] == cjs["defaults"]


def test_should_notify_severities_and_quiet_hours():
    res = _run_node_vm(
        r"""
        const base = api.cloneDefaultPrefs();

        // Default severities (quiet hours disabled)
        const defaults = {
          info: api.shouldNotify(base, { severity: 'info', hourOfDay: 14 }),
          warning: api.shouldNotify(base, { severity: 'warning', hourOfDay: 14 }),
          high: api.shouldNotify(base, { severity: 'high', hourOfDay: 14 }),
          critical: api.shouldNotify(base, { severity: 'critical', hourOfDay: 14 }),
          unknown: api.shouldNotify(base, { severity: 'debug', hourOfDay: 14 }),
          missing: api.shouldNotify(base, { hourOfDay: 14 }),
        };

        // Midnight-crossing quiet hours: 22..6
        const overnight = Object.assign({}, base, {
          severities: { info: true, warning: true, high: true, critical: true },
          quietHours: { enabled: true, startHour: 22, endHour: 6 },
        });
        const overnightChecks = {
          warnAt21: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 21 }),
          warnAt22: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 22 }),
          warnAt23: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 23 }),
          warnAt0: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 0 }),
          warnAt5: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 5 }),
          warnAt6: api.shouldNotify(overnight, { severity: 'warning', hourOfDay: 6 }),
          highAt2: api.shouldNotify(overnight, { severity: 'high', hourOfDay: 2 }),
          infoAt2: api.shouldNotify(overnight, { severity: 'info', hourOfDay: 2 }),
          criticalAt2Default: api.shouldNotify(overnight, { severity: 'critical', hourOfDay: 2 }),
          criticalAt2EventDisallowed: api.shouldNotify(overnight, {
            severity: 'critical',
            hourOfDay: 2,
            allowCriticalInQuietHours: false,
          }),
          criticalAt2PrefDisallowed: api.shouldNotify(
            Object.assign({}, overnight, { allowCriticalInQuietHours: false }),
            { severity: 'critical', hourOfDay: 2 }
          ),
          criticalAt2QhDisallowed: api.shouldNotify(
            Object.assign({}, overnight, {
              quietHours: { enabled: true, startHour: 22, endHour: 6, allowCriticalInQuietHours: false },
            }),
            { severity: 'critical', hourOfDay: 2 }
          ),
          criticalToggleOff: api.shouldNotify(
            Object.assign({}, overnight, {
              severities: { info: true, warning: true, high: true, critical: false },
            }),
            { severity: 'critical', hourOfDay: 2 }
          ),
        };

        // Daytime quiet hours: 9..17
        const daytime = Object.assign({}, base, {
          quietHours: { enabled: true, startHour: 9, endHour: 17 },
        });
        const daytimeChecks = {
          warnAt8: api.shouldNotify(daytime, { severity: 'warning', hourOfDay: 8 }),
          warnAt9: api.shouldNotify(daytime, { severity: 'warning', hourOfDay: 9 }),
          warnAt12: api.shouldNotify(daytime, { severity: 'warning', hourOfDay: 12 }),
          warnAt16: api.shouldNotify(daytime, { severity: 'warning', hourOfDay: 16 }),
          warnAt17: api.shouldNotify(daytime, { severity: 'warning', hourOfDay: 17 }),
          criticalAt12: api.shouldNotify(daytime, { severity: 'critical', hourOfDay: 12 }),
        };

        // Equal start/end window (empty window)
        const zeroWindow = Object.assign({}, base, {
          quietHours: { enabled: true, startHour: 10, endHour: 10 },
        });
        const zeroWindowAllows = api.shouldNotify(zeroWindow, { severity: 'warning', hourOfDay: 10 });

        return { defaults, overnightChecks, daytimeChecks, zeroWindowAllows };
        """
    )

    assert res["defaults"] == {
        "info": False,
        "warning": True,
        "high": True,
        "critical": True,
        "unknown": False,
        "missing": False,
    }
    assert res["overnightChecks"] == {
        "warnAt21": True,
        "warnAt22": False,
        "warnAt23": False,
        "warnAt0": False,
        "warnAt5": False,
        "warnAt6": True,
        "highAt2": False,
        "infoAt2": False,
        "criticalAt2Default": True,
        "criticalAt2EventDisallowed": False,
        "criticalAt2PrefDisallowed": False,
        "criticalAt2QhDisallowed": False,
        "criticalToggleOff": False,
    }
    assert res["daytimeChecks"] == {
        "warnAt8": True,
        "warnAt9": False,
        "warnAt12": False,
        "warnAt16": False,
        "warnAt17": True,
        "criticalAt12": True,
    }
    assert res["zeroWindowAllows"] is True


def test_store_persistence_clamping_corrupt_storage_and_subscriptions():
    res = _run_node_vm(
        r"""
        const backing = {};
        const mockStorage = {
          getItem(key) { return Object.prototype.hasOwnProperty.call(backing, key) ? backing[key] : null; },
          setItem(key, val) { backing[key] = String(val); },
        };

        const store = api.createNotificationPrefsStore({ storage: mockStorage });
        const initial = store.get();

        // Immutability check
        initial.volume = 0.99;
        initial.severities.info = true;
        const afterExternalMutate = store.get();

        // Subscriptions + clamping
        const events = [];
        const unsubA = store.subscribe(function (prefs) { events.push({ sub: 'A', volume: prefs.volume }); });
        store.subscribe(function () { throw new Error('listener boom'); });
        const unsubB = store.subscribe(function (prefs) { events.push({ sub: 'B', startHour: prefs.quietHours.startHour, endHour: prefs.quietHours.endHour }); });

        const clampedHigh = store.update({
          soundEnabled: true,
          volume: 2.75,
          quietHours: { enabled: true, startHour: 30, endHour: -5 },
          severities: { info: true },
          desktopNotifications: true,
        });

        unsubA();
        const clampedLow = store.set({
          volume: -0.4,
          quietHours: { startHour: 0, endHour: 23 },
        });
        unsubB();

        const nanFallback = store.update({
          volume: NaN,
          quietHours: { startHour: 'not-a-number', endHour: null },
        });

        // Reload from persisted storage
        const reloaded = api.createNotificationPrefsStore({ storage: mockStorage }).get();

        // Reset
        const afterReset = store.reset();

        // Corrupt JSON storage fallback
        const corruptStorage = {
          getItem() { return '{invalid-json'; },
          setItem() { throw new Error('quota exceeded'); },
        };
        const corruptStore = api.createNotificationPrefsStore({ storage: corruptStorage, storageKey: 'custom_key' });
        const corruptInitial = corruptStore.get();
        const corruptAfterWrite = corruptStore.update({ soundEnabled: true, volume: 0.8 });

        // Throwing getItem storage fallback
        const throwingStorage = {
          getItem() { throw new Error('storage blocked'); },
          setItem() { throw new Error('storage blocked'); },
        };
        const throwingInitial = api.createNotificationPrefsStore({ storage: throwingStorage }).get();

        // Non-object JSON storage fallback
        const arrayStorage = {
          getItem() { return '[1, 2, 3]'; },
          setItem() {},
        };
        const arrayInitial = api.createNotificationPrefsStore({ storage: arrayStorage }).get();

        // No-arg store creation and convenience methods
        const defaultStore = api.createNotificationPrefsStore();
        defaultStore.update({ soundEnabled: true, quietHours: { enabled: true, startHour: 22, endHour: 6 } });
        const storeShouldNotifyWarnQuiet = defaultStore.shouldNotify({ severity: 'warning', hourOfDay: 23 });
        const storeShouldNotifyCritQuiet = defaultStore.shouldNotify({ severity: 'critical', hourOfDay: 23 });
        const storeChimeNoAudio = defaultStore.playAlertChime('warning', null);

        return {
          afterExternalMutate,
          clampedHigh,
          clampedLow,
          nanFallback,
          reloaded,
          afterReset,
          events,
          savedRaw: backing['smart_traffic_notif_prefs'],
          corruptInitial,
          corruptAfterWrite,
          throwingInitial,
          arrayInitial,
          storeShouldNotifyWarnQuiet,
          storeShouldNotifyCritQuiet,
          storeChimeNoAudio,
        };
        """
    )

    assert res["afterExternalMutate"]["volume"] == 0.5
    assert res["afterExternalMutate"]["severities"]["info"] is False

    assert res["clampedHigh"]["soundEnabled"] is True
    assert res["clampedHigh"]["volume"] == 1
    assert res["clampedHigh"]["quietHours"] == {"enabled": True, "startHour": 23, "endHour": 0}
    assert res["clampedHigh"]["severities"]["info"] is True
    assert res["clampedHigh"]["desktopNotifications"] is True

    assert res["clampedLow"]["volume"] == 0
    assert res["clampedLow"]["quietHours"] == {"enabled": True, "startHour": 0, "endHour": 23}

    # NaN/invalid inputs preserve previous valid values
    assert res["nanFallback"]["volume"] == 0
    assert res["nanFallback"]["quietHours"] == {"enabled": True, "startHour": 0, "endHour": 23}

    assert res["reloaded"] == res["nanFallback"]
    assert res["afterReset"]["soundEnabled"] is False
    assert res["afterReset"]["volume"] == 0.5
    assert json.loads(res["savedRaw"]) == res["afterReset"]

    # Subscribers: A got first update only; B got both despite throwing subscriber in between
    assert res["events"] == [
        {"sub": "A", "volume": 1},
        {"sub": "B", "startHour": 23, "endHour": 0},
        {"sub": "B", "startHour": 0, "endHour": 23},
    ]

    assert res["corruptInitial"]["volume"] == 0.5
    assert res["corruptAfterWrite"]["soundEnabled"] is True
    assert res["corruptAfterWrite"]["volume"] == 0.8
    assert res["throwingInitial"]["volume"] == 0.5
    assert res["arrayInitial"]["volume"] == 0.5
    assert res["storeShouldNotifyWarnQuiet"] is False
    assert res["storeShouldNotifyCritQuiet"] is True
    assert res["storeChimeNoAudio"] is False


def test_play_alert_chime_mocked_audio_context_and_fallbacks():
    res = _run_node_vm(
        r"""
        const calls = [];
        function makeMockAudioContext() {
          const record = {
            resumed: false,
            oscType: null,
            freqCalls: [],
            gainCalls: [],
            rampCalls: [],
            connections: [],
            startedAt: null,
            stoppedAt: null,
          };
          calls.push(record);
          return {
            state: 'suspended',
            currentTime: 10,
            destination: { id: 'dest' },
            resume() { record.resumed = true; return Promise.resolve(); },
            createOscillator() {
              return {
                set type(v) { record.oscType = v; },
                get type() { return record.oscType; },
                frequency: {
                  setValueAtTime(val, t) { record.freqCalls.push([val, t]); },
                },
                connect(target) { record.connections.push(target); },
                start(t) { record.startedAt = t; },
                stop(t) { record.stoppedAt = t; },
              };
            },
            createGain() {
              const gainNode = {
                id: 'gain',
                gain: {
                  setValueAtTime(val, t) { record.gainCalls.push([val, t]); },
                  exponentialRampToValueAtTime(val, t) { record.rampCalls.push([val, t]); },
                },
                connect(target) { record.connections.push(target); },
              };
              return gainNode;
            },
          };
        }

        const enabledPrefs = { soundEnabled: true, volume: 0.75 };
        const okWarning = api.playAlertChime('warning', enabledPrefs, makeMockAudioContext);
        const okHigh = api.playAlertChime('high', enabledPrefs, makeMockAudioContext);
        const okCritical = api.playAlertChime('critical', enabledPrefs, makeMockAudioContext);

        // Muted / zero volume / disabled severity / unavailable Web Audio / throwing factory
        const muted = api.playAlertChime('warning', { soundEnabled: false, volume: 0.75 }, makeMockAudioContext);
        const zeroVol = api.playAlertChime('warning', { soundEnabled: true, volume: 0 }, makeMockAudioContext);
        const disabledSev = api.playAlertChime('info', enabledPrefs, makeMockAudioContext);
        const noAudio = api.playAlertChime('critical', enabledPrefs, null);
        const throwingAudio = api.playAlertChime('critical', enabledPrefs, function () {
          throw new Error('audio blocked');
        });

        return {
          okWarning,
          okHigh,
          okCritical,
          muted,
          zeroVol,
          disabledSev,
          noAudio,
          throwingAudio,
          calls,
        };
        """
    )

    assert res["okWarning"] is True
    assert res["okHigh"] is True
    assert res["okCritical"] is True
    assert res["muted"] is False
    assert res["zeroVol"] is False
    assert res["disabledSev"] is False
    assert res["noAudio"] is False
    assert res["throwingAudio"] is False

    assert len(res["calls"]) == 3
    freqs = [c["freqCalls"][0][0] for c in res["calls"]]
    assert len(set(freqs)) == 3, f"Expected distinct frequencies for warning/high/critical, got {freqs}"
    assert freqs[0] < freqs[1] < freqs[2]

    for call in res["calls"]:
        assert call["resumed"] is True
        assert call["gainCalls"] == [[0.75, 10]]
        assert len(call["rampCalls"]) == 1
        assert call["startedAt"] == 10
        assert call["stoppedAt"] > 10
        assert len(call["connections"]) == 2
        assert call["connections"][1] == {"id": "dest"}


def test_static_csp_compliance():
    source = JS_FILE.read_text(encoding="utf-8")

    assert "'use strict'" in source or '"use strict"' in source
    assert source.lstrip().startswith("/*") or source.lstrip().startswith("(function")

    forbidden_patterns = [
        (r"\beval\s*\(", "eval() is forbidden under strict CSP"),
        (r"\bnew\s+Function\b", "new Function is forbidden under strict CSP"),
        (r"\binnerHTML\b", "innerHTML is forbidden under strict CSP"),
        (r"\bouterHTML\b", "outerHTML is forbidden under strict CSP"),
        (r"\bdocument\.write\b", "document.write is forbidden under strict CSP"),
        (r"\bon[a-z]+\s*=", "inline event handlers are forbidden under strict CSP"),
        (r"javascript:", "javascript: URIs are forbidden under strict CSP"),
        (r"https?://", "external/CDN URLs are forbidden"),
    ]
    for pattern, reason in forbidden_patterns:
        assert re.search(pattern, source, flags=re.IGNORECASE) is None, f"CSP violation: {reason}"
