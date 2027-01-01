"""Deterministic fault-injection & resilience chaos harness (stdlib-only).

Examples:
    python3 scripts/chaos_harness.py --list-profiles
    python3 scripts/chaos_harness.py --profile camera_flap --iterations 200 --seed 42
    python3 scripts/chaos_harness.py --profile severe_degradation --iterations 100 --json
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import json
import math
import random
import sys
import threading
import time
from typing import Any, Callable


class InjectedChaosError(RuntimeError):
    """Raised by FaultInjector when a chaos error fault is triggered."""

    def __init__(self, operation: str, profile_name: str, message: str | None = None) -> None:
        self.operation = operation
        self.profile_name = profile_name
        super().__init__(
            message
            or f"Injected chaos error during operation '{operation}' (profile='{profile_name}')"
        )


def _validate_finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {type(value).__name__}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return numeric


@dataclass(frozen=True)
class ChaosProfile:
    """Validated configuration for deterministic fault injection."""

    name: str
    latency_ms: float = 0.0
    latency_jitter_ms: float = 0.0
    error_rate: float = 0.0
    drop_rate: float = 0.0
    seed: int = 42

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-empty string")

        latency_ms = _validate_finite_number(self.latency_ms, "latency_ms")
        if latency_ms < 0.0:
            raise ValueError(f"latency_ms must be non-negative, got {latency_ms}")

        latency_jitter_ms = _validate_finite_number(self.latency_jitter_ms, "latency_jitter_ms")
        if latency_jitter_ms < 0.0:
            raise ValueError(f"latency_jitter_ms must be non-negative, got {latency_jitter_ms}")

        error_rate = _validate_finite_number(self.error_rate, "error_rate")
        if not (0.0 <= error_rate <= 1.0):
            raise ValueError(f"error_rate must be between 0.0 and 1.0, got {error_rate}")

        drop_rate = _validate_finite_number(self.drop_rate, "drop_rate")
        if not (0.0 <= drop_rate <= 1.0):
            raise ValueError(f"drop_rate must be between 0.0 and 1.0, got {drop_rate}")

        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"seed must be an integer, got {type(self.seed).__name__}")

        object.__setattr__(self, "latency_ms", latency_ms)
        object.__setattr__(self, "latency_jitter_ms", latency_jitter_ms)
        object.__setattr__(self, "error_rate", error_rate)
        object.__setattr__(self, "drop_rate", drop_rate)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the profile to a JSON-compatible dictionary."""
        return asdict(self)


PRESET_PROFILES: dict[str, ChaosProfile] = {
    "camera_flap": ChaosProfile(
        name="camera_flap",
        latency_ms=25.0,
        latency_jitter_ms=15.0,
        error_rate=0.05,
        drop_rate=0.20,
        seed=42,
    ),
    "db_slow": ChaosProfile(
        name="db_slow",
        latency_ms=150.0,
        latency_jitter_ms=50.0,
        error_rate=0.02,
        drop_rate=0.0,
        seed=42,
    ),
    "network_jitter": ChaosProfile(
        name="network_jitter",
        latency_ms=80.0,
        latency_jitter_ms=60.0,
        error_rate=0.03,
        drop_rate=0.05,
        seed=42,
    ),
    "severe_degradation": ChaosProfile(
        name="severe_degradation",
        latency_ms=300.0,
        latency_jitter_ms=150.0,
        error_rate=0.25,
        drop_rate=0.15,
        seed=42,
    ),
}


class FaultInjector:
    """Thread-safe deterministic seeded fault injector."""

    def __init__(
        self,
        profile: ChaosProfile,
        *,
        sleep_fn: Callable[[float], Any] = time.sleep,
    ) -> None:
        if not isinstance(profile, ChaosProfile):
            raise TypeError(f"profile must be a ChaosProfile, got {type(profile).__name__}")
        if not callable(sleep_fn):
            raise TypeError("sleep_fn must be callable")
        self.profile = profile
        self._sleep_fn = sleep_fn
        self._rng = random.Random(profile.seed)
        self._lock = threading.Lock()

    def _sample_fault(self) -> tuple[str, float]:
        """Sample the next deterministic fault under the RNG lock."""
        with self._lock:
            drop_roll = self._rng.random()
            if drop_roll < self.profile.drop_rate:
                return ("drop", 0.0)

            error_roll = self._rng.random()
            if error_roll < self.profile.error_rate:
                return ("error", 0.0)

            base = self.profile.latency_ms
            jitter = self.profile.latency_jitter_ms
            if base > 0.0 or jitter > 0.0:
                if base == 0.0:
                    delay_ms = self._rng.uniform(0.0, jitter)
                elif jitter > 0.0:
                    delay_ms = max(0.0, base + self._rng.uniform(-jitter, jitter))
                else:
                    delay_ms = base
                if delay_ms > 0.0:
                    return ("latency", float(delay_ms))

            return ("none", 0.0)

    def _inject(self, operation: str = "op", *, apply_sleep: bool = True) -> dict[str, Any]:
        fault_type, delay_ms = self._sample_fault()

        if fault_type == "drop":
            return {
                "injected": True,
                "fault_type": "drop",
                "latency_ms": 0.0,
                "dropped": True,
            }

        if fault_type == "error":
            raise InjectedChaosError(operation=operation, profile_name=self.profile.name)

        if fault_type == "latency":
            if apply_sleep:
                self._sleep_fn(delay_ms / 1000.0)
            return {
                "injected": True,
                "fault_type": "latency",
                "latency_ms": delay_ms,
                "dropped": False,
            }

        return {
            "injected": False,
            "fault_type": "none",
            "latency_ms": 0.0,
            "dropped": False,
        }

    def maybe_inject(self, operation: str = "op") -> dict[str, Any]:
        """Potentially inject a deterministic fault for the given operation."""
        return self._inject(operation=operation, apply_sleep=True)

    def run_simulation(
        self,
        iterations: int = 100,
        *,
        simulate_sleep: bool = False,
    ) -> dict[str, Any]:
        """Run a reproducible fault-injection simulation and return a summary report."""
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 0:
            raise ValueError(f"iterations must be a non-negative integer, got {iterations!r}")

        errors = 0
        drops = 0
        delayed = 0
        clean = 0
        total_injected_latency_ms = 0.0

        for idx in range(iterations):
            try:
                outcome = self._inject(operation=f"op_{idx}", apply_sleep=simulate_sleep)
            except InjectedChaosError:
                errors += 1
                continue

            fault_type = outcome["fault_type"]
            if fault_type == "drop":
                drops += 1
            elif fault_type == "latency":
                delayed += 1
                total_injected_latency_ms += float(outcome["latency_ms"])
            else:
                clean += 1

        return {
            "total_ops": iterations,
            "errors": errors,
            "drops": drops,
            "delayed": delayed,
            "clean": clean,
            "total_injected_latency_ms": round(total_injected_latency_ms, 3),
            "profile": self.profile.to_dict(),
        }


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"iterations must be non-negative, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Deterministic fault-injection & resilience chaos harness.",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PRESET_PROFILES),
        default="network_jitter",
        help="Built-in chaos profile preset to run (default: network_jitter).",
    )
    parser.add_argument(
        "--iterations",
        type=_non_negative_int,
        default=100,
        help="Number of simulated operations to execute (default: 100).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional integer RNG seed override for the selected profile.",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="List all built-in chaos profiles and exit.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _format_profiles_text() -> str:
    lines = ["Available chaos profiles:"]
    for name in sorted(PRESET_PROFILES):
        p = PRESET_PROFILES[name]
        lines.append(
            f"  - {p.name}: latency={p.latency_ms:.1f}ms (±{p.latency_jitter_ms:.1f}ms), "
            f"error_rate={p.error_rate:.2f}, drop_rate={p.drop_rate:.2f}, seed={p.seed}"
        )
    return "\n".join(lines)


def _format_report_text(report: dict[str, Any]) -> str:
    profile = report["profile"]
    return "\n".join(
        [
            f"Chaos Simulation Report (profile={profile['name']}, seed={profile['seed']})",
            f"  total_ops:                 {report['total_ops']}",
            f"  errors:                    {report['errors']}",
            f"  drops:                     {report['drops']}",
            f"  delayed:                   {report['delayed']}",
            f"  clean:                     {report['clean']}",
            f"  total_injected_latency_ms: {report['total_injected_latency_ms']:.3f}",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_profiles:
        if args.json_output:
            payload = {name: PRESET_PROFILES[name].to_dict() for name in sorted(PRESET_PROFILES)}
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(_format_profiles_text())
        return 0

    profile = PRESET_PROFILES[args.profile]
    if args.seed is not None:
        profile = replace(profile, seed=args.seed)

    injector = FaultInjector(profile)
    report = injector.run_simulation(iterations=args.iterations, simulate_sleep=False)

    if args.json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_report_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
