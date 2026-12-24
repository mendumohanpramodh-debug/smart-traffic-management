"""Deterministic unit tests for the standalone traffic alert rules engine."""

from __future__ import annotations

import json
import math
import threading

import pytest

from core.alert_rules import (
    AlertEvent,
    AlertRule,
    AlertRulesEngine,
    AlertSeverity,
    default_traffic_rules,
)


class TestAlertRuleOperatorsAndValidation:
    @pytest.mark.parametrize(
        ("operator", "threshold", "value", "expected"),
        [
            (">", 10.0, 10.1, True),
            (">", 10.0, 10.0, False),
            (">", 10.0, 9.9, False),
            (">=", 10.0, 10.1, True),
            (">=", 10.0, 10.0, True),
            (">=", 10.0, 9.9, False),
            ("<", 5.0, 4.9, True),
            ("<", 5.0, 5.0, False),
            ("<", 5.0, 5.1, False),
            ("<=", 5.0, 4.9, True),
            ("<=", 5.0, 5.0, True),
            ("<=", 5.0, 5.1, False),
            ("==", 3.0, 3.0, True),
            ("==", 3.0, 3.1, False),
            ("!=", 0.0, 1.0, True),
            ("!=", 0.0, 0.0, False),
        ],
    )
    def test_all_comparison_operators(self, operator, threshold, value, expected):
        rule = AlertRule(
            "op_test",
            "Operator Test",
            "metric_x",
            operator,
            threshold,
            for_seconds=0.0,
            cooldown_seconds=60.0,
        )
        assert rule.matches(value) is expected

        engine = AlertRulesEngine([rule])
        events = engine.evaluate({"metric_x": value}, now=100.0)
        if expected:
            assert len(events) == 1
            assert events[0].status == "firing"
            assert events[0].value == value
        else:
            assert events == []

    def test_nan_never_matches(self):
        for op in (">", ">=", "<", "<=", "==", "!="):
            rule = AlertRule("nan_rule", "NaN Rule", "m", op, 1.0)
            assert rule.matches(math.nan) is False

    def test_rule_is_frozen_and_validates_inputs(self):
        rule = AlertRule("r1", "Rule 1", "fps", "<", 5.0)
        with pytest.raises(AttributeError):
            rule.threshold = 10.0  # type: ignore[misc]

        with pytest.raises(ValueError, match="Unsupported operator"):
            AlertRule("r1", "Rule 1", "fps", "~=", 5.0)

        with pytest.raises(ValueError, match="for_seconds"):
            AlertRule("r1", "Rule 1", "fps", "<", 5.0, for_seconds=-1.0)

        with pytest.raises(ValueError, match="cooldown_seconds"):
            AlertRule("r1", "Rule 1", "fps", "<", 5.0, cooldown_seconds=-5.0)

        with pytest.raises(ValueError, match="rule_id"):
            AlertRule("  ", "Rule 1", "fps", "<", 5.0)

        with pytest.raises(ValueError, match="Duplicate rule_id"):
            AlertRulesEngine([rule, rule])

    def test_alert_event_validation(self):
        with pytest.raises(ValueError, match="status"):
            AlertEvent(
                rule_id="r1",
                status="pending",
                severity=AlertSeverity.WARNING,
                metric_key="m",
                value=1.0,
                threshold=0.5,
                triggered_at=10.0,
                message="invalid",
            )


class TestHysteresisCooldownAndResolution:
    def test_sustained_duration_hysteresis_suppresses_brief_spikes(self):
        rule = AlertRule(
            "congestion",
            "High Congestion",
            "lane_density",
            ">=",
            0.8,
            severity=AlertSeverity.HIGH,
            for_seconds=10.0,
            cooldown_seconds=60.0,
        )
        engine = AlertRulesEngine([rule])

        # Brief spike lasts 8s (< 10s), then drops back to normal.
        assert engine.evaluate({"lane_density": 0.9}, now=100.0) == []
        assert engine.evaluate({"lane_density": 0.92}, now=108.0) == []
        assert engine.active_alerts() == []

        # Drop to normal resets hysteresis timer.
        assert engine.evaluate({"lane_density": 0.5}, now=109.0) == []

        # New sustained breach starts at t=120; still pending at t=129.
        assert engine.evaluate({"lane_density": 0.85}, now=120.0) == []
        assert engine.evaluate({"lane_density": 0.86}, now=129.0) == []
        assert engine.active_alerts() == []

        # Fires at t=130 (sustained for exactly 10.0s).
        events = engine.evaluate(
            {"lane_density": 0.88}, now=130.0, context={"lane": "north"}
        )
        assert len(events) == 1
        evt = events[0]
        assert evt.rule_id == "congestion"
        assert evt.status == "firing"
        assert evt.severity == AlertSeverity.HIGH
        assert evt.value == 0.88
        assert evt.threshold == 0.8
        assert evt.triggered_at == 130.0
        assert evt.context == {"lane": "north"}
        assert len(engine.active_alerts()) == 1

    def test_cooldown_suppression_while_remaining_in_breach(self):
        rule = AlertRule(
            "fps_drop",
            "FPS Drop",
            "camera_fps",
            "<",
            5.0,
            severity=AlertSeverity.WARNING,
            for_seconds=0.0,
            cooldown_seconds=60.0,
        )
        engine = AlertRulesEngine([rule])

        first = engine.evaluate({"camera_fps": 3.0}, now=1000.0)
        assert len(first) == 1
        assert first[0].status == "firing"

        # Within cooldown window: suppressed.
        assert engine.evaluate({"camera_fps": 2.5}, now=1030.0) == []
        assert engine.evaluate({"camera_fps": 2.0}, now=1059.9) == []

        # Cooldown elapsed (60s): re-emits firing event.
        second = engine.evaluate({"camera_fps": 1.5}, now=1060.0)
        assert len(second) == 1
        assert second[0].status == "firing"
        assert second[0].value == 1.5
        assert second[0].triggered_at == 1060.0

        # Suppressed again until 1120.0.
        assert engine.evaluate({"camera_fps": 1.0}, now=1100.0) == []

    def test_auto_resolution_and_refiring_after_resolution(self):
        rule = AlertRule(
            "burst",
            "Violation Burst",
            "violations_per_minute",
            ">=",
            5.0,
            severity=AlertSeverity.CRITICAL,
            for_seconds=5.0,
            cooldown_seconds=300.0,
        )
        engine = AlertRulesEngine([rule])

        # Sustain breach for 5s -> fires at t=15.
        assert engine.evaluate({"violations_per_minute": 6.0}, now=10.0) == []
        fired = engine.evaluate({"violations_per_minute": 7.0}, now=15.0)
        assert len(fired) == 1
        assert fired[0].status == "firing"
        assert engine.summary()["active_count"] == 1

        # Return to normal -> emits resolved event and clears active alerts.
        resolved = engine.evaluate(
            {"violations_per_minute": 2.0}, now=20.0, context={"intersection": "main"}
        )
        assert len(resolved) == 1
        assert resolved[0].status == "resolved"
        assert resolved[0].value == 2.0
        assert resolved[0].triggered_at == 20.0
        assert resolved[0].context == {"intersection": "main"}
        assert engine.active_alerts() == []
        assert engine.summary()["active_count"] == 0

        # Staying normal does not emit duplicate resolved events.
        assert engine.evaluate({"violations_per_minute": 1.0}, now=25.0) == []

        # Re-firing after resolution is NOT blocked by prior 300s cooldown,
        # but still respects for_seconds=5.0 hysteresis.
        assert engine.evaluate({"violations_per_minute": 8.0}, now=30.0) == []
        assert engine.evaluate({"violations_per_minute": 8.0}, now=34.0) == []
        refired = engine.evaluate({"violations_per_minute": 9.0}, now=35.0)
        assert len(refired) == 1
        assert refired[0].status == "firing"
        assert refired[0].triggered_at == 35.0

        summary = engine.summary()
        assert summary["total_fired"] == 2
        assert summary["total_resolved"] == 1
        assert summary["active_count"] == 1
        assert summary["by_severity"]["critical"] == 1


class TestEdgeCasesAndDefaults:
    def test_disabled_rules_never_fire(self):
        disabled = AlertRule(
            "disabled_rule",
            "Disabled Rule",
            "camera_fps",
            "<",
            10.0,
            enabled=False,
            for_seconds=0.0,
        )
        engine = AlertRulesEngine([disabled])

        assert engine.evaluate({"camera_fps": 1.0}, now=10.0) == []
        assert engine.active_alerts() == []
        summary = engine.summary()
        assert summary["total_rules"] == 1
        assert summary["enabled_rules"] == 0
        assert summary["active_count"] == 0

    def test_missing_and_invalid_metrics_do_not_fire_or_resolve(self):
        rule = AlertRule(
            "fps_low",
            "Low FPS",
            "camera_fps",
            "<",
            5.0,
            for_seconds=0.0,
            cooldown_seconds=100.0,
        )
        engine = AlertRulesEngine([rule])

        # Missing metric before firing -> no events.
        assert engine.evaluate({"other_metric": 1.0}, now=10.0) == []
        assert engine.evaluate({"camera_fps": math.nan}, now=11.0) == []
        assert engine.active_alerts() == []

        # Fire normally.
        assert len(engine.evaluate({"camera_fps": 2.0}, now=12.0)) == 1
        assert len(engine.active_alerts()) == 1

        # Missing or NaN metric while firing must NOT spuriously resolve the alert.
        assert engine.evaluate({"other_metric": 99.0}, now=15.0) == []
        assert engine.evaluate({"camera_fps": math.nan}, now=16.0) == []
        assert len(engine.active_alerts()) == 1

    def test_default_traffic_rules_cover_core_scenarios(self):
        rules = default_traffic_rules()
        assert len(rules) == 4
        ids = {r.rule_id for r in rules}
        assert ids == {
            "high_lane_congestion",
            "violation_burst_rate",
            "prolonged_emergency_preemption",
            "camera_fps_drop",
        }

        engine = AlertRulesEngine()
        assert len(engine.rules) == 4

        breach_metrics = {
            "max_lane_density": 0.95,
            "violations_per_minute": 8.0,
            "emergency_preemption_seconds": 75.0,
            "camera_fps": 2.5,
        }
        # Start breaches at t=0; none fire immediately due to hysteresis.
        assert engine.evaluate(breach_metrics, now=0.0) == []

        # At t=5: prolonged_emergency_preemption (for_seconds=5) fires.
        ev5 = engine.evaluate(breach_metrics, now=5.0)
        assert {e.rule_id for e in ev5} == {"prolonged_emergency_preemption"}

        # At t=10: violation_burst_rate and camera_fps_drop (for_seconds=10) fire.
        ev10 = engine.evaluate(breach_metrics, now=10.0)
        assert {e.rule_id for e in ev10} == {"violation_burst_rate", "camera_fps_drop"}

        # At t=15: high_lane_congestion (for_seconds=15) fires.
        ev15 = engine.evaluate(breach_metrics, now=15.0)
        assert {e.rule_id for e in ev15} == {"high_lane_congestion"}

        assert engine.summary()["active_count"] == 4

    def test_json_serializability_of_events_active_alerts_and_summary(self):
        engine = AlertRulesEngine(
            [
                AlertRule(
                    "json_rule",
                    "JSON Rule",
                    "max_lane_density",
                    ">=",
                    0.8,
                    severity=AlertSeverity.HIGH,
                    for_seconds=0.0,
                    cooldown_seconds=60.0,
                )
            ]
        )
        events = engine.evaluate(
            {"max_lane_density": 0.91},
            now=500.0,
            context={"camera": "cam-1", "lane": "east"},
        )
        assert len(events) == 1

        event_dict = events[0].to_dict()
        active = engine.active_alerts()
        summary = engine.summary()
        rules_dicts = [r.to_dict() for r in engine.rules]

        # Must serialize cleanly via standard json.dumps and round-trip.
        payload = json.dumps(
            {
                "event": event_dict,
                "active_alerts": active,
                "summary": summary,
                "rules": rules_dicts,
            }
        )
        decoded = json.loads(payload)
        assert decoded["event"]["status"] == "firing"
        assert decoded["event"]["severity"] == "high"
        assert decoded["event"]["context"] == {"camera": "cam-1", "lane": "east"}
        assert decoded["summary"]["active_count"] == 1
        assert decoded["active_alerts"][0]["rule_id"] == "json_rule"

    def test_thread_safety_under_concurrent_evaluations(self):
        engine = AlertRulesEngine(
            [
                AlertRule(
                    "concurrent_rule",
                    "Concurrent Rule",
                    "metric_a",
                    ">",
                    10.0,
                    for_seconds=0.0,
                    cooldown_seconds=10.0,
                )
            ]
        )
        errors: list[Exception] = []

        def worker(offset: int) -> None:
            try:
                for step in range(50):
                    val = 20.0 if step % 2 == 0 else 1.0
                    engine.evaluate({"metric_a": val}, now=float(offset * 100 + step))
                    engine.active_alerts()
                    engine.summary()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert engine.summary()["evaluations"] == 200
