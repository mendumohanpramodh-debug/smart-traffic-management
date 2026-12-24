"""Self-contained unit tests for ``core.clock``."""

from __future__ import annotations

import math
import re
import threading
import time
from datetime import datetime, timezone

import pytest

from core.clock import Clock, FrozenClock, SystemClock, parse_utc_iso

_UTC_ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class TestClockProtocol:
    def test_system_clock_satisfies_protocol(self) -> None:
        assert isinstance(SystemClock(), Clock)

    def test_frozen_clock_satisfies_protocol(self) -> None:
        assert isinstance(FrozenClock(), Clock)

    def test_custom_clock_satisfies_protocol(self) -> None:
        class CustomClock:
            def now(self) -> float:
                return 0.0

            def monotonic(self) -> float:
                return 0.0

            def utc_now(self) -> datetime:
                return datetime(1970, 1, 1, tzinfo=timezone.utc)

            def utc_now_iso(self) -> str:
                return "1970-01-01T00:00:00Z"

        assert isinstance(CustomClock(), Clock)

    def test_incomplete_object_does_not_satisfy_protocol(self) -> None:
        class IncompleteClock:
            def now(self) -> float:
                return 0.0

        assert not isinstance(IncompleteClock(), Clock)
        assert not isinstance(object(), Clock)


class TestSystemClock:
    def test_monotonicity(self) -> None:
        clock = SystemClock()
        samples = [clock.monotonic() for _ in range(50)]
        assert all(b >= a for a, b in zip(samples, samples[1:]))

    def test_now_returns_positive_finite_epoch(self) -> None:
        clock = SystemClock()
        before = time.time()
        reading = clock.now()
        after = time.time()
        assert math.isfinite(reading)
        assert before - 1.0 <= reading <= after + 1.0

    def test_utc_now_is_timezone_aware_utc(self) -> None:
        clock = SystemClock()
        dt = clock.utc_now()
        assert dt.tzinfo is timezone.utc
        assert dt.utcoffset().total_seconds() == 0

    def test_utc_now_iso_format_and_round_trip(self) -> None:
        clock = SystemClock()
        iso_str = clock.utc_now_iso()
        assert _UTC_ISO_Z_RE.match(iso_str), f"Unexpected ISO format: {iso_str!r}"
        parsed = parse_utc_iso(iso_str)
        assert parsed.tzinfo is timezone.utc
        assert abs(parsed.timestamp() - clock.now()) < 2.0


class TestFrozenClock:
    def test_defaults_and_determinism(self) -> None:
        clock = FrozenClock()
        assert clock.now() == 1700000000.0
        assert clock.monotonic() == 0.0
        assert clock.utc_now() == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
        assert clock.utc_now_iso() == "2023-11-14T22:13:20Z"

        # Repeated reads never drift.
        assert clock.now() == 1700000000.0
        assert clock.monotonic() == 0.0
        assert clock.utc_now_iso() == "2023-11-14T22:13:20Z"

    def test_custom_initialization(self) -> None:
        # 2026-12-24T12:00:00Z
        epoch = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        clock = FrozenClock(epoch=epoch, monotonic_start=42.5)
        assert clock.now() == epoch
        assert clock.monotonic() == 42.5
        assert clock.utc_now_iso() == "2026-12-24T12:00:00Z"

    def test_advance_updates_epoch_and_monotonic_atomically(self) -> None:
        clock = FrozenClock(epoch=1700000000.0, monotonic_start=10.0)
        new_epoch = clock.advance(12.5)
        assert new_epoch == 1700000012.5
        assert clock.now() == 1700000012.5
        assert clock.monotonic() == 22.5

        # Zero advance is a valid no-op.
        assert clock.advance(0) == 1700000012.5
        assert clock.monotonic() == 22.5

    def test_set_epoch_preserves_monotonic(self) -> None:
        clock = FrozenClock(epoch=1700000000.0, monotonic_start=5.0)
        clock.advance(10.0)
        target_epoch = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        clock.set_epoch(target_epoch)

        assert clock.now() == target_epoch
        assert clock.monotonic() == 15.0
        assert clock.utc_now_iso() == "2026-12-24T12:00:00Z"

    def test_sleep_advances_virtual_clock_without_blocking(self) -> None:
        clock = FrozenClock(epoch=1700000000.0, monotonic_start=0.0)
        wall_start = time.monotonic()
        clock.sleep(3600.0)
        wall_elapsed = time.monotonic() - wall_start

        assert clock.now() == 1700003600.0
        assert clock.monotonic() == 3600.0
        assert wall_elapsed < 1.0

    @pytest.mark.parametrize("bad_value", [-0.001, -1.0, float("nan"), float("inf"), float("-inf")])
    def test_advance_rejects_negative_and_non_finite(self, bad_value: float) -> None:
        clock = FrozenClock()
        with pytest.raises(ValueError):
            clock.advance(bad_value)
        assert clock.now() == 1700000000.0
        assert clock.monotonic() == 0.0

    @pytest.mark.parametrize("bad_value", [-0.1, -10.0, float("nan"), float("inf"), float("-inf")])
    def test_sleep_rejects_negative_and_non_finite(self, bad_value: float) -> None:
        clock = FrozenClock()
        with pytest.raises(ValueError):
            clock.sleep(bad_value)
        assert clock.now() == 1700000000.0
        assert clock.monotonic() == 0.0

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_set_epoch_rejects_non_finite(self, bad_value: float) -> None:
        clock = FrozenClock()
        with pytest.raises(ValueError):
            clock.set_epoch(bad_value)
        assert clock.now() == 1700000000.0

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_init_rejects_non_finite(self, bad_value: float) -> None:
        with pytest.raises(ValueError):
            FrozenClock(epoch=bad_value)
        with pytest.raises(ValueError):
            FrozenClock(monotonic_start=bad_value)

    def test_bool_inputs_are_rejected(self) -> None:
        clock = FrozenClock()
        with pytest.raises(TypeError):
            FrozenClock(epoch=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            FrozenClock(monotonic_start=False)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            clock.advance(True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            clock.set_epoch(False)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            clock.sleep(True)  # type: ignore[arg-type]

    def test_concurrent_advance_is_thread_safe(self) -> None:
        clock = FrozenClock(epoch=1700000000.0, monotonic_start=0.0)
        num_threads = 8
        iterations_per_thread = 500
        step = 0.25  # Exact binary float to avoid IEEE-754 rounding drift.
        barrier = threading.Barrier(num_threads)
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                barrier.wait()
                for _ in range(iterations_per_thread):
                    clock.advance(step)
            except BaseException as exc:  # pragma: no cover - defensive capture
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors
        expected_delta = num_threads * iterations_per_thread * step
        assert clock.monotonic() == expected_delta
        assert clock.now() == 1700000000.0 + expected_delta


class TestParseUtcIso:
    def test_round_trip_with_frozen_clock(self) -> None:
        epoch = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        clock = FrozenClock(epoch=epoch)
        iso_str = clock.utc_now_iso()
        assert iso_str == "2026-12-24T12:00:00Z"
        parsed = parse_utc_iso(iso_str)
        assert parsed == datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        assert parsed.tzinfo is timezone.utc

    def test_supports_z_and_plus_zero_offset(self) -> None:
        dt_z = parse_utc_iso("2026-12-24T12:00:00Z")
        dt_z_lower = parse_utc_iso("2026-12-24T12:00:00z")
        dt_offset = parse_utc_iso("2026-12-24T12:00:00+00:00")
        expected = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

        assert dt_z == expected
        assert dt_z_lower == expected
        assert dt_offset == expected
        assert dt_z.tzinfo is timezone.utc
        assert dt_offset.tzinfo is timezone.utc

    def test_normalizes_non_utc_offset_to_utc(self) -> None:
        parsed_plus = parse_utc_iso("2026-12-24T17:30:00+05:30")
        parsed_minus = parse_utc_iso("2026-12-24T08:00:00-04:00")
        expected = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

        assert parsed_plus == expected
        assert parsed_plus.tzinfo is timezone.utc
        assert parsed_minus == expected
        assert parsed_minus.tzinfo is timezone.utc

    def test_preserves_fractional_seconds(self) -> None:
        parsed = parse_utc_iso("2026-12-24T12:00:00.123456Z")
        assert parsed == datetime(2026, 12, 24, 12, 0, 0, 123456, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "invalid_value",
        [
            "",
            "   ",
            "not-a-timestamp",
            "2026-12-24T12:00:00",  # naive timestamp without timezone
        ],
    )
    def test_rejects_invalid_or_naive_strings(self, invalid_value: str) -> None:
        with pytest.raises(ValueError):
            parse_utc_iso(invalid_value)

    def test_rejects_non_string_input(self) -> None:
        with pytest.raises(TypeError):
            parse_utc_iso(1700000000)  # type: ignore[arg-type]
