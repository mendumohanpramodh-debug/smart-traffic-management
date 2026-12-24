"""Self-contained unit tests for detection.thermal_throttle."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import threading

import pytest

try:
    from detection import thermal_throttle
except ModuleNotFoundError:
    _module_path = (
        Path(__file__).resolve().parent.parent / "detection" / "thermal_throttle.py"
    )
    _spec = importlib.util.spec_from_file_location(
        "detection.thermal_throttle", _module_path
    )
    assert _spec is not None and _spec.loader is not None
    thermal_throttle = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = thermal_throttle
    _spec.loader.exec_module(thermal_throttle)

ThermalLevel = thermal_throttle.ThermalLevel
ThrottleDecision = thermal_throttle.ThrottleDecision
ThrottlePolicy = thermal_throttle.ThrottlePolicy
ThermalThrottleController = thermal_throttle.ThermalThrottleController
read_cpu_load_ratio = thermal_throttle.read_cpu_load_ratio
read_system_temperature_c = thermal_throttle.read_system_temperature_c


def _make_controller(
    policy: ThrottlePolicy | None = None,
    *,
    base_fps: float = 15.0,
) -> ThermalThrottleController:
    return ThermalThrottleController(
        policy=policy,
        base_fps=base_fps,
        temp_reader=lambda: None,
        load_reader=lambda: None,
    )


class TestThrottlePolicyValidation:
    def test_defaults(self) -> None:
        policy = ThrottlePolicy()
        assert policy.warm_temp_c == 65.0
        assert policy.hot_temp_c == 75.0
        assert policy.critical_temp_c == 85.0
        assert policy.hysteresis_c == 3.0
        assert policy.warm_load_ratio == 0.8
        assert policy.hot_load_ratio == 1.2
        assert policy.critical_load_ratio == 1.8

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"warm_temp_c": 75.0, "hot_temp_c": 75.0, "critical_temp_c": 85.0},
            {"warm_temp_c": 80.0, "hot_temp_c": 75.0, "critical_temp_c": 85.0},
            {"warm_temp_c": 65.0, "hot_temp_c": 85.0, "critical_temp_c": 85.0},
            {"warm_temp_c": 65.0, "hot_temp_c": 90.0, "critical_temp_c": 85.0},
            {"hysteresis_c": -0.5},
            {"warm_load_ratio": 0.0},
            {"warm_load_ratio": -0.2},
            {"warm_load_ratio": 1.2, "hot_load_ratio": 1.2, "critical_load_ratio": 1.8},
            {"warm_load_ratio": 1.4, "hot_load_ratio": 1.2, "critical_load_ratio": 1.8},
            {"warm_load_ratio": 0.8, "hot_load_ratio": 1.8, "critical_load_ratio": 1.8},
            {"warm_load_ratio": 0.8, "hot_load_ratio": 2.0, "critical_load_ratio": 1.8},
            {"warm_temp_c": float("nan")},
            {"critical_load_ratio": float("inf")},
        ],
    )
    def test_invalid_policy_raises_value_error(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            ThrottlePolicy(**kwargs)

    @pytest.mark.parametrize("bad_fps", [0.0, -5.0, float("nan"), float("inf")])
    def test_invalid_base_fps_raises_value_error(self, bad_fps: float) -> None:
        with pytest.raises(ValueError):
            _make_controller(base_fps=bad_fps)


class TestEscalation:
    def test_temperature_escalation_profiles(self) -> None:
        ctrl = _make_controller(base_fps=15.0)

        normal = ctrl.evaluate(temp_c=50.0, load_ratio=0.3)
        assert normal.level is ThermalLevel.NORMAL
        assert normal.frame_stride == 1
        assert normal.target_fps == 15.0
        assert normal.resolution_scale == 1.0

        warm = ctrl.evaluate(temp_c=65.0, load_ratio=0.3)
        assert warm.level is ThermalLevel.WARM
        assert warm.frame_stride == 2
        assert warm.target_fps == 7.5
        assert warm.resolution_scale == 0.85

        hot = ctrl.evaluate(temp_c=75.0, load_ratio=0.3)
        assert hot.level is ThermalLevel.HOT
        assert hot.frame_stride == 3
        assert hot.target_fps == 5.0
        assert hot.resolution_scale == 0.75

        critical = ctrl.evaluate(temp_c=85.0, load_ratio=0.3)
        assert critical.level is ThermalLevel.CRITICAL
        assert critical.frame_stride == 5
        assert critical.target_fps == 3.0
        assert critical.resolution_scale == 0.5

    def test_cpu_load_escalation_profiles(self) -> None:
        ctrl = _make_controller(base_fps=30.0)

        normal = ctrl.evaluate(temp_c=45.0, load_ratio=0.79)
        assert normal.level is ThermalLevel.NORMAL
        assert normal.frame_stride == 1
        assert normal.target_fps == 30.0

        warm = ctrl.evaluate(temp_c=45.0, load_ratio=0.80)
        assert warm.level is ThermalLevel.WARM
        assert warm.frame_stride == 2
        assert warm.target_fps == 15.0

        hot = ctrl.evaluate(temp_c=45.0, load_ratio=1.20)
        assert hot.level is ThermalLevel.HOT
        assert hot.frame_stride == 3
        assert hot.target_fps == 10.0

        critical = ctrl.evaluate(temp_c=45.0, load_ratio=1.80)
        assert critical.level is ThermalLevel.CRITICAL
        assert critical.frame_stride == 5
        assert critical.target_fps == 6.0

    def test_combined_temp_and_load_uses_higher_severity(self) -> None:
        ctrl = _make_controller()
        decision = ctrl.evaluate(temp_c=66.0, load_ratio=1.5)
        assert decision.level is ThermalLevel.HOT
        assert "cpu load ratio" in decision.reason


class TestHysteresis:
    def test_step_down_hold_and_recovery(self) -> None:
        ctrl = _make_controller()

        # Escalate to CRITICAL
        assert ctrl.evaluate(temp_c=86.0, load_ratio=0.2).level is ThermalLevel.CRITICAL

        # Hold CRITICAL while temp > 85 - 3 = 82C
        hold_crit = ctrl.evaluate(temp_c=82.5, load_ratio=0.2)
        assert hold_crit.level is ThermalLevel.CRITICAL
        assert "hysteresis" in hold_crit.reason

        # Recover to HOT at <= 82C
        step_hot = ctrl.evaluate(temp_c=82.0, load_ratio=0.2)
        assert step_hot.level is ThermalLevel.HOT

        # Hold HOT while temp > 75 - 3 = 72C
        hold_hot = ctrl.evaluate(temp_c=73.0, load_ratio=0.2)
        assert hold_hot.level is ThermalLevel.HOT
        assert "hysteresis" in hold_hot.reason

        # Recover to WARM at <= 72C
        step_warm = ctrl.evaluate(temp_c=72.0, load_ratio=0.2)
        assert step_warm.level is ThermalLevel.WARM

        # Hold WARM while temp > 65 - 3 = 62C
        hold_warm = ctrl.evaluate(temp_c=63.0, load_ratio=0.2)
        assert hold_warm.level is ThermalLevel.WARM
        assert "hysteresis" in hold_warm.reason

        # Recover to NORMAL at <= 62C
        recovered = ctrl.evaluate(temp_c=62.0, load_ratio=0.2)
        assert recovered.level is ThermalLevel.NORMAL

    def test_multi_band_drop_respects_lower_band_hysteresis(self) -> None:
        ctrl = _make_controller()
        assert ctrl.evaluate(temp_c=88.0, load_ratio=0.1).level is ThermalLevel.CRITICAL
        # 63.5C is below CRITICAL (82) and HOT (72), but above WARM release (62)
        assert ctrl.evaluate(temp_c=63.5, load_ratio=0.1).level is ThermalLevel.WARM
        assert ctrl.evaluate(temp_c=55.0, load_ratio=0.1).level is ThermalLevel.NORMAL


class TestSensorFallbackAndReaders:
    def test_none_sensors_fallback_to_normal(self) -> None:
        ctrl = _make_controller()
        assert ctrl.evaluate(temp_c=86.0, load_ratio=0.2).level is ThermalLevel.CRITICAL

        decision = ctrl.evaluate()
        assert decision.level is ThermalLevel.NORMAL
        assert decision.temp_c is None
        assert decision.load_ratio is None
        assert decision.frame_stride == 1
        assert decision.resolution_scale == 1.0
        assert "unavailable" in decision.reason

    def test_failing_and_nan_readers_fallback_gracefully(self) -> None:
        def broken_temp() -> float | None:
            raise RuntimeError("sensor read error")

        ctrl = ThermalThrottleController(
            temp_reader=broken_temp,
            load_reader=lambda: float("nan"),
        )
        decision = ctrl.evaluate()
        assert decision.level is ThermalLevel.NORMAL
        assert decision.temp_c is None
        assert decision.load_ratio is None

    def test_read_system_temperature_c(self, tmp_path: Path) -> None:
        z0 = tmp_path / "thermal_zone0"
        z1 = tmp_path / "thermal_zone1"
        z2 = tmp_path / "thermal_zone2"
        z0.mkdir()
        z1.mkdir()
        z2.mkdir()
        (z0 / "temp").write_text("54250\n", encoding="utf-8")
        (z1 / "temp").write_text("71500\n", encoding="utf-8")
        (z2 / "temp").write_text("not-a-number\n", encoding="utf-8")

        assert read_system_temperature_c(tmp_path) == pytest.approx(71.5)
        assert read_system_temperature_c(tmp_path / "missing") is None

    def test_read_cpu_load_ratio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(thermal_throttle.os, "getloadavg", lambda: (3.0, 2.0, 1.0))
        monkeypatch.setattr(thermal_throttle.os, "cpu_count", lambda: 4)
        assert read_cpu_load_ratio() == pytest.approx(0.75)

        monkeypatch.setattr(thermal_throttle.os, "cpu_count", lambda: None)
        assert read_cpu_load_ratio() is None


class TestStrideSerializationAndThreadSafety:
    @pytest.mark.parametrize(
        ("temp_c", "expected_stride", "expected_indices"),
        [
            (40.0, 1, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]),
            (66.0, 2, [0, 2, 4, 6, 8]),
            (76.0, 3, [0, 3, 6, 9]),
            (86.0, 5, [0, 5]),
        ],
    )
    def test_should_process_frame_stride_math(
        self,
        temp_c: float,
        expected_stride: int,
        expected_indices: list[int],
    ) -> None:
        ctrl = _make_controller()
        decision = ctrl.evaluate(temp_c=temp_c, load_ratio=0.1)
        assert decision.frame_stride == expected_stride
        processed = [i for i in range(10) if ctrl.should_process_frame(i)]
        assert processed == expected_indices

    def test_decision_to_dict_json_serializable(self) -> None:
        ctrl = _make_controller(base_fps=15.0)
        decision = ctrl.evaluate(temp_c=78.5, load_ratio=0.95)
        payload = decision.to_dict()
        encoded = json.dumps(payload)
        decoded = json.loads(encoded)

        assert decoded == {
            "level": "HOT",
            "temp_c": 78.5,
            "load_ratio": 0.95,
            "frame_stride": 3,
            "target_fps": 5.0,
            "resolution_scale": 0.75,
            "reason": decision.reason,
        }

    def test_concurrent_evaluate_and_frame_checks(self) -> None:
        ctrl = _make_controller()
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for step in range(50):
                    temp = 50.0 + ((tid * 7 + step) % 45)
                    load = 0.2 + ((step % 20) * 0.1)
                    decision = ctrl.evaluate(temp_c=temp, load_ratio=load)
                    assert decision.frame_stride in (1, 2, 3, 5)
                    _ = ctrl.should_process_frame(step)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
