"""Self-contained unit tests for scripts/chaos_harness.py."""

from __future__ import annotations

import concurrent.futures
import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.chaos_harness import (  # noqa: E402
    PRESET_PROFILES,
    ChaosProfile,
    FaultInjector,
    InjectedChaosError,
    main,
)


class TestChaosProfileValidation:
    def test_valid_defaults_and_bounds(self) -> None:
        profile = ChaosProfile(name="baseline")
        assert profile.name == "baseline"
        assert profile.latency_ms == 0.0
        assert profile.latency_jitter_ms == 0.0
        assert profile.error_rate == 0.0
        assert profile.drop_rate == 0.0
        assert profile.seed == 42

        extreme = ChaosProfile(
            name="extreme",
            latency_ms=0,
            latency_jitter_ms=10,
            error_rate=1.0,
            drop_rate=1.0,
            seed=0,
        )
        assert extreme.error_rate == 1.0
        assert extreme.drop_rate == 1.0
        assert isinstance(extreme.latency_ms, float)

    @pytest.mark.parametrize("bad_name", ["", "   ", 123, None])
    def test_invalid_name_rejected(self, bad_name) -> None:
        with pytest.raises(ValueError, match="name"):
            ChaosProfile(name=bad_name)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_rate", [-0.01, 1.01, math.nan, math.inf, -math.inf, True])
    def test_invalid_error_rate_rejected(self, bad_rate) -> None:
        with pytest.raises(ValueError, match="error_rate"):
            ChaosProfile(name="bad_err", error_rate=bad_rate)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_rate", [-0.5, 1.5, math.nan, math.inf, False])
    def test_invalid_drop_rate_rejected(self, bad_rate) -> None:
        with pytest.raises(ValueError, match="drop_rate"):
            ChaosProfile(name="bad_drop", drop_rate=bad_rate)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_latency", [-1.0, -0.001, math.nan, math.inf, True])
    def test_invalid_latency_rejected(self, bad_latency) -> None:
        with pytest.raises(ValueError, match="latency_ms"):
            ChaosProfile(name="bad_lat", latency_ms=bad_latency)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_jitter", [-5.0, math.nan, math.inf, False])
    def test_invalid_latency_jitter_rejected(self, bad_jitter) -> None:
        with pytest.raises(ValueError, match="latency_jitter_ms"):
            ChaosProfile(name="bad_jit", latency_jitter_ms=bad_jitter)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_seed", [1.5, "42", True])
    def test_invalid_seed_rejected(self, bad_seed) -> None:
        with pytest.raises(ValueError, match="seed"):
            ChaosProfile(name="bad_seed", seed=bad_seed)  # type: ignore[arg-type]

    def test_preset_profiles_exist_and_are_valid(self) -> None:
        expected = {"camera_flap", "db_slow", "network_jitter", "severe_degradation"}
        assert expected.issubset(PRESET_PROFILES.keys())
        for name in expected:
            profile = PRESET_PROFILES[name]
            assert isinstance(profile, ChaosProfile)
            assert profile.name == name


class TestFaultInjectorBehavior:
    def test_deterministic_seeded_reproducibility(self) -> None:
        profile_a = ChaosProfile(
            name="repro",
            latency_ms=40.0,
            latency_jitter_ms=20.0,
            error_rate=0.2,
            drop_rate=0.15,
            seed=1337,
        )
        profile_b = ChaosProfile(
            name="repro",
            latency_ms=40.0,
            latency_jitter_ms=20.0,
            error_rate=0.2,
            drop_rate=0.15,
            seed=1337,
        )
        profile_diff = ChaosProfile(
            name="repro",
            latency_ms=40.0,
            latency_jitter_ms=20.0,
            error_rate=0.2,
            drop_rate=0.15,
            seed=9999,
        )

        report_a = FaultInjector(profile_a).run_simulation(iterations=200)
        report_b = FaultInjector(profile_b).run_simulation(iterations=200)
        report_diff = FaultInjector(profile_diff).run_simulation(iterations=200)

        assert report_a == report_b
        assert report_a["total_ops"] == 200
        assert (
            report_a["errors"] + report_a["drops"] + report_a["delayed"] + report_a["clean"]
            == 200
        )
        assert report_a["total_injected_latency_ms"] != report_diff["total_injected_latency_ms"]

    def test_pure_error_injection(self) -> None:
        profile = ChaosProfile(name="always_error", error_rate=1.0, seed=7)
        injector = FaultInjector(profile)

        with pytest.raises(InjectedChaosError) as exc_info:
            injector.maybe_inject(operation="db_write")
        assert exc_info.value.operation == "db_write"
        assert exc_info.value.profile_name == "always_error"

        report = FaultInjector(profile).run_simulation(iterations=25)
        assert report["errors"] == 25
        assert report["drops"] == 0
        assert report["delayed"] == 0
        assert report["clean"] == 0
        assert report["total_injected_latency_ms"] == 0.0

    def test_pure_drop_injection(self) -> None:
        profile = ChaosProfile(name="always_drop", drop_rate=1.0, seed=7)
        injector = FaultInjector(profile)

        outcome = injector.maybe_inject(operation="frame_read")
        assert outcome == {
            "injected": True,
            "fault_type": "drop",
            "latency_ms": 0.0,
            "dropped": True,
        }

        report = FaultInjector(profile).run_simulation(iterations=30)
        assert report["drops"] == 30
        assert report["errors"] == 0
        assert report["delayed"] == 0
        assert report["clean"] == 0

    def test_pure_clean_profile(self) -> None:
        profile = ChaosProfile(name="clean", seed=1)
        injector = FaultInjector(profile)

        outcome = injector.maybe_inject(operation="healthcheck")
        assert outcome == {
            "injected": False,
            "fault_type": "none",
            "latency_ms": 0.0,
            "dropped": False,
        }

        report = FaultInjector(profile).run_simulation(iterations=40)
        assert report["clean"] == 40
        assert report["errors"] == 0
        assert report["drops"] == 0
        assert report["delayed"] == 0
        assert report["total_injected_latency_ms"] == 0.0

    def test_sleep_fn_injection_without_wall_clock_delay(self) -> None:
        recorded_sleeps: list[float] = []
        profile = ChaosProfile(
            name="slow_no_wait",
            latency_ms=5000.0,
            latency_jitter_ms=0.0,
            error_rate=0.0,
            drop_rate=0.0,
            seed=11,
        )
        injector = FaultInjector(profile, sleep_fn=recorded_sleeps.append)

        outcome = injector.maybe_inject(operation="slow_op")
        assert outcome["injected"] is True
        assert outcome["fault_type"] == "latency"
        assert outcome["latency_ms"] == 5000.0
        assert outcome["dropped"] is False
        assert recorded_sleeps == [5.0]

        # run_simulation with simulate_sleep=False must not invoke sleep_fn
        recorded_sleeps.clear()
        report_no_sleep = injector.run_simulation(iterations=10, simulate_sleep=False)
        assert recorded_sleeps == []
        assert report_no_sleep["delayed"] == 10
        assert report_no_sleep["total_injected_latency_ms"] == 50000.0

        # run_simulation with simulate_sleep=True invokes injected sleep_fn
        report_with_sleep = injector.run_simulation(iterations=4, simulate_sleep=True)
        assert recorded_sleeps == [5.0, 5.0, 5.0, 5.0]
        assert report_with_sleep["delayed"] == 4

    def test_thread_safety_concurrent_maybe_inject(self) -> None:
        recorded_sleeps: list[float] = []
        profile = PRESET_PROFILES["severe_degradation"]
        injector = FaultInjector(profile, sleep_fn=recorded_sleeps.append)

        def worker(idx: int) -> str:
            try:
                res = injector.maybe_inject(operation=f"op_{idx}")
                return str(res["fault_type"])
            except InjectedChaosError:
                return "error"

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(worker, range(160)))

        assert len(outcomes) == 160
        assert set(outcomes).issubset({"error", "drop", "latency", "none"})

    def test_invalid_iterations_rejected(self) -> None:
        injector = FaultInjector(PRESET_PROFILES["db_slow"])
        with pytest.raises(ValueError, match="iterations"):
            injector.run_simulation(iterations=-1)


class TestCLI:
    def test_list_profiles_text_and_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--list-profiles"])
        assert rc == 0
        out = capsys.readouterr().out
        for name in ("camera_flap", "db_slow", "network_jitter", "severe_degradation"):
            assert name in out

        rc_json = main(["--list-profiles", "--json"])
        assert rc_json == 0
        parsed = json.loads(capsys.readouterr().out)
        assert set(parsed.keys()) >= {"camera_flap", "db_slow", "network_jitter", "severe_degradation"}
        assert parsed["db_slow"]["name"] == "db_slow"

    def test_cli_json_simulation_output_is_reproducible(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = ["--profile", "camera_flap", "--iterations", "50", "--seed", "123", "--json"]
        assert main(args) == 0
        first = json.loads(capsys.readouterr().out)

        assert main(args) == 0
        second = json.loads(capsys.readouterr().out)

        assert first == second
        assert first["total_ops"] == 50
        assert first["profile"]["name"] == "camera_flap"
        assert first["profile"]["seed"] == 123
        assert (
            first["errors"] + first["drops"] + first["delayed"] + first["clean"] == 50
        )

    def test_cli_subprocess_execution(self) -> None:
        script_path = ROOT / "scripts" / "chaos_harness.py"
        proc = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "--profile",
                "severe_degradation",
                "--iterations",
                "30",
                "--seed",
                "77",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        assert payload["total_ops"] == 30
        assert payload["profile"]["name"] == "severe_degradation"
        assert payload["profile"]["seed"] == 77
