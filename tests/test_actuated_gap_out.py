"""Deterministic unit tests for the traffic-actuated gap-out/max-out controller."""

from __future__ import annotations

import math

import pytest

from signal_control.actuated_gap_out import (
    ActuatedPhaseTimer,
    GapOutConfig,
    PhaseDecision,
)


class TestGapOutConfigValidation:
    def test_defaults(self) -> None:
        cfg = GapOutConfig()
        assert cfg.min_green_s == 8.0
        assert cfg.max_green_s == 50.0
        assert cfg.initial_passage_s == 3.5
        assert cfg.min_gap_s == 1.5
        assert cfg.time_before_reduction_s == 15.0
        assert cfg.time_to_reduce_s == 20.0

    def test_boundary_equal_values_are_valid(self) -> None:
        cfg = GapOutConfig(
            min_green_s=10.0,
            max_green_s=10.0,
            initial_passage_s=2.0,
            min_gap_s=2.0,
            time_before_reduction_s=0.0,
            time_to_reduce_s=0.0,
        )
        assert cfg.min_green_s == cfg.max_green_s
        assert cfg.min_gap_s == cfg.initial_passage_s

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"min_green_s": 0.0},
            {"min_green_s": -1.0},
            {"min_green_s": 60.0, "max_green_s": 50.0},
            {"min_gap_s": 0.0},
            {"min_gap_s": -0.5},
            {"min_gap_s": 4.0, "initial_passage_s": 3.5},
            {"time_before_reduction_s": -1.0},
            {"time_to_reduce_s": -5.0},
            {"min_green_s": math.nan},
            {"max_green_s": math.inf},
            {"initial_passage_s": True},
        ],
    )
    def test_invalid_configs_raise_value_error(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            GapOutConfig(**kwargs)


class TestActuatedPhaseTimer:
    def test_min_green_hold_protects_phase_even_without_actuations(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(100.0)

        # Even though headway (7.5s) exceeds initial_passage_s (3.5s), min_green_s (8.0s) holds.
        decision = timer.evaluate(107.5, conflicting_demand=True)
        assert isinstance(decision, PhaseDecision)
        assert decision.should_terminate is False
        assert decision.reason == "min_green_hold"
        assert decision.elapsed_s == pytest.approx(7.5)
        assert decision.current_gap_s == pytest.approx(7.5)
        assert decision.allowable_gap_s == pytest.approx(3.5)
        assert decision.remaining_max_s == pytest.approx(42.5)

        # Also holds during min_green when conflicting_demand=False.
        decision_no_conflict = timer.evaluate(105.0, conflicting_demand=False)
        assert decision_no_conflict.should_terminate is False
        assert decision_no_conflict.reason == "min_green_hold"

    def test_vehicle_actuations_extend_green_and_reset_gap_timer(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(0.0)

        # Arrival at t=7.0 keeps gap well below 3.5s when min_green expires at t=8.0.
        timer.record_actuation(7.0)
        decision = timer.evaluate(9.5, conflicting_demand=True)
        assert decision.should_terminate is False
        assert decision.reason == "active_flow"
        assert decision.elapsed_s == pytest.approx(9.5)
        assert decision.current_gap_s == pytest.approx(2.5)
        assert decision.allowable_gap_s == pytest.approx(3.5)
        assert decision.remaining_max_s == pytest.approx(40.5)

        # Another arrival at t=10.0 resets the gap timer again.
        timer.record_actuation(10.0)
        decision2 = timer.evaluate(12.0, conflicting_demand=True)
        assert decision2.should_terminate is False
        assert decision2.reason == "active_flow"
        assert decision2.current_gap_s == pytest.approx(2.0)

    def test_gap_out_when_headway_exceeds_allowable_gap(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(0.0)
        timer.record_actuation(7.0)

        # Still active at gap=3.4s (< 3.5s).
        still_active = timer.evaluate(10.4, conflicting_demand=True)
        assert still_active.should_terminate is False
        assert still_active.reason == "active_flow"

        # Gaps out once gap reaches/exceeds 3.5s.
        gapped_out = timer.evaluate(10.6, conflicting_demand=True)
        assert gapped_out.should_terminate is True
        assert gapped_out.reason == "gap_out"
        assert gapped_out.elapsed_s == pytest.approx(10.6)
        assert gapped_out.current_gap_s == pytest.approx(3.6)
        assert gapped_out.allowable_gap_s == pytest.approx(3.5)
        assert gapped_out.remaining_max_s == pytest.approx(39.4)

    def test_volume_density_gap_reduction_curve(self) -> None:
        cfg = GapOutConfig(
            min_green_s=8.0,
            max_green_s=50.0,
            initial_passage_s=3.5,
            min_gap_s=1.5,
            time_before_reduction_s=15.0,
            time_to_reduce_s=20.0,
        )
        timer = ActuatedPhaseTimer(cfg)
        timer.start_phase(10.0)

        # Before time_before_reduction_s (elapsed 0..15s): flat at initial_passage_s.
        assert timer.allowable_gap(10.0) == pytest.approx(3.5)
        assert timer.allowable_gap(20.0) == pytest.approx(3.5)
        assert timer.allowable_gap(25.0) == pytest.approx(3.5)

        # Linear reduction between elapsed=15s (t=25) and elapsed=35s (t=45).
        assert timer.allowable_gap(30.0) == pytest.approx(3.0)  # 25% of reduction
        assert timer.allowable_gap(35.0) == pytest.approx(2.5)  # 50% of reduction
        assert timer.allowable_gap(40.0) == pytest.approx(2.0)  # 75% of reduction
        assert timer.allowable_gap(45.0) == pytest.approx(1.5)  # 100% of reduction

        # Clamped at min_gap_s beyond elapsed=35s.
        assert timer.allowable_gap(55.0) == pytest.approx(1.5)

    def test_gap_reduction_causes_earlier_gap_out_later_in_phase(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(0.0)

        # Maintain flow with 2.0s headways up to t=34.0.
        for t in range(2, 36, 2):
            timer.record_actuation(float(t))

        # At t=35.0 (elapsed=35s), allowable_gap has reduced to 1.5s.
        # Last actuation was at t=34.0 -> gap=1.0s < 1.5s -> still active.
        active = timer.evaluate(35.0, conflicting_demand=True)
        assert active.should_terminate is False
        assert active.reason == "active_flow"
        assert active.allowable_gap_s == pytest.approx(1.5)

        # At t=35.6, gap=1.6s > 1.5s -> gaps out even though 1.6s < initial_passage_s (3.5s).
        gapped = timer.evaluate(35.6, conflicting_demand=True)
        assert gapped.should_terminate is True
        assert gapped.reason == "gap_out"
        assert gapped.current_gap_s == pytest.approx(1.6)
        assert gapped.allowable_gap_s == pytest.approx(1.5)

    def test_zero_time_to_reduce_steps_immediately_to_min_gap(self) -> None:
        cfg = GapOutConfig(
            initial_passage_s=4.0,
            min_gap_s=1.0,
            time_before_reduction_s=10.0,
            time_to_reduce_s=0.0,
        )
        timer = ActuatedPhaseTimer(cfg)
        timer.start_phase(0.0)

        assert timer.allowable_gap(9.9) == pytest.approx(4.0)
        assert timer.allowable_gap(10.0) == pytest.approx(1.0)
        assert timer.allowable_gap(20.0) == pytest.approx(1.0)

    def test_max_out_hard_cap_under_continuous_arrivals(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(0.0)

        # Continuous vehicle stream every 1.0s (always < min_gap_s=1.5s).
        for t in range(1, 50):
            timer.record_actuation(float(t))
            decision = timer.evaluate(float(t), conflicting_demand=True)
            assert decision.should_terminate is False
            expected_reason = "min_green_hold" if t < 8 else "active_flow"
            assert decision.reason == expected_reason

        # Even with a fresh actuation at t=50.0, max_green_s forces max_out.
        timer.record_actuation(50.0)
        maxed = timer.evaluate(50.0, conflicting_demand=True)
        assert maxed.should_terminate is True
        assert maxed.reason == "max_out"
        assert maxed.elapsed_s == pytest.approx(50.0)
        assert maxed.current_gap_s == pytest.approx(0.0)
        assert maxed.remaining_max_s == pytest.approx(0.0)

    def test_holds_green_when_no_conflicting_demand(self) -> None:
        timer = ActuatedPhaseTimer()
        timer.start_phase(0.0)

        # After min_green with no actuations (gap=20s >> allowable_gap) and no conflict -> hold.
        decision = timer.evaluate(20.0, conflicting_demand=False)
        assert decision.should_terminate is False
        assert decision.reason == "no_conflicting_demand"
        assert decision.current_gap_s == pytest.approx(20.0)

        # Even past max_green_s, rests in green when conflicting_demand=False.
        past_max = timer.evaluate(75.0, conflicting_demand=False)
        assert past_max.should_terminate is False
        assert past_max.reason == "no_conflicting_demand"
        assert past_max.remaining_max_s == pytest.approx(0.0)

        # The instant conflicting demand appears, terminates immediately via max_out.
        conflict_arrives = timer.evaluate(75.0, conflicting_demand=True)
        assert conflict_arrives.should_terminate is True
        assert conflict_arrives.reason == "max_out"

    def test_lifecycle_errors_and_phase_restart(self) -> None:
        timer = ActuatedPhaseTimer()
        assert timer.is_active is False

        with pytest.raises(RuntimeError):
            timer.record_actuation(1.0)
        with pytest.raises(RuntimeError):
            timer.allowable_gap(1.0)
        with pytest.raises(RuntimeError):
            timer.evaluate(1.0)

        timer.start_phase(50.0)
        assert timer.is_active is True
        assert timer.phase_start == 50.0
        assert timer.last_actuation == 50.0

        with pytest.raises(ValueError):
            timer.record_actuation(49.0)
        with pytest.raises(ValueError):
            timer.allowable_gap(49.0)
        with pytest.raises(ValueError):
            timer.evaluate(49.0)

        # Restarting phase resets elapsed and gap timers cleanly.
        timer.record_actuation(60.0)
        timer.start_phase(100.0)
        decision = timer.evaluate(102.0, conflicting_demand=True)
        assert decision.should_terminate is False
        assert decision.reason == "min_green_hold"
        assert decision.elapsed_s == pytest.approx(2.0)
        assert decision.current_gap_s == pytest.approx(2.0)
