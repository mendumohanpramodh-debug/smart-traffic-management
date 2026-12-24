"""Self-contained unit tests for core.resource_watchdog."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import pytest

from core import resource_watchdog as rw
from core.resource_watchdog import (
    ResourceSnapshot,
    ResourceWatchdog,
    WatchdogThresholds,
    sample_process_resources,
)


def _sequence_sampler(snapshots: list[ResourceSnapshot]):
    """Return a callable yielding snapshots sequentially, repeating the last."""
    idx = 0

    def _sample() -> ResourceSnapshot:
        nonlocal idx
        snap = snapshots[min(idx, len(snapshots) - 1)]
        idx += 1
        return snap

    return _sample


class TestSampleProcessResources:
    def test_real_sample_returns_valid_snapshot(self) -> None:
        before = time.time()
        snap = sample_process_resources()
        after = time.time()

        assert isinstance(snap, ResourceSnapshot)
        assert before - 1.0 <= snap.timestamp <= after + 1.0
        assert snap.rss_mb > 0.0
        assert snap.thread_count >= 1
        if os.path.isdir("/proc/self/fd"):
            assert snap.open_fds > 0
        else:
            assert snap.open_fds == -1

        as_dict = snap.to_dict()
        assert set(as_dict.keys()) == {"timestamp", "rss_mb", "open_fds", "thread_count"}
        assert as_dict["timestamp"] == snap.timestamp
        assert as_dict["rss_mb"] == snap.rss_mb
        assert as_dict["open_fds"] == snap.open_fds
        assert as_dict["thread_count"] == snap.thread_count

    def test_fallback_when_proc_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rw, "_PROC_STATUS_PATH", "/nonexistent/proc/status")
        monkeypatch.setattr(rw, "_PROC_FD_PATH", "/nonexistent/proc/fd")

        snap = sample_process_resources()
        assert snap.open_fds == -1
        assert snap.thread_count >= 1
        # On POSIX systems resource.getrusage provides positive peak RSS.
        if rw.resource is not None:
            assert snap.rss_mb > 0.0


class TestThresholdValidation:
    def test_default_thresholds_are_valid(self) -> None:
        t = WatchdogThresholds()
        assert t.max_rss_mb == 1024.0
        assert t.max_open_fds == 512
        assert t.max_threads == 128
        assert t.growth_window == 5
        assert t.rss_growth_mb_threshold == 100.0

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_rss_mb": 0},
            {"max_rss_mb": -10.0},
            {"max_rss_mb": float("nan")},
            {"max_rss_mb": True},
            {"max_open_fds": 0},
            {"max_open_fds": -5},
            {"max_open_fds": False},
            {"max_threads": 0},
            {"max_threads": -1},
            {"growth_window": 1},
            {"growth_window": 0},
            {"rss_growth_mb_threshold": 0.0},
            {"rss_growth_mb_threshold": -25.0},
        ],
    )
    def test_invalid_thresholds_raise_value_error(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            WatchdogThresholds(**kwargs)

    @pytest.mark.parametrize("bad_size", [0, -1, True])
    def test_invalid_history_size_raises(self, bad_size: Any) -> None:
        with pytest.raises(ValueError):
            ResourceWatchdog(history_size=bad_size)

    @pytest.mark.parametrize("bad_interval", [0, -1.0, float("nan"), True])
    def test_invalid_start_interval_raises(self, bad_interval: Any) -> None:
        wd = ResourceWatchdog()
        with pytest.raises(ValueError):
            wd.start(interval_s=bad_interval)


class TestThresholdAlerts:
    def test_healthy_snapshot_produces_no_alerts(self) -> None:
        snap = ResourceSnapshot(timestamp=100.0, rss_mb=128.0, open_fds=24, thread_count=4)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(
                max_rss_mb=512.0, max_open_fds=100, max_threads=32
            ),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is True
        assert result["alerts"] == []
        assert result["snapshot"] == snap.to_dict()

    def test_rss_threshold_alert(self) -> None:
        snap = ResourceSnapshot(timestamp=101.0, rss_mb=600.0, open_fds=20, thread_count=4)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(max_rss_mb=512.0),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is False
        assert len(result["alerts"]) == 1
        alert = result["alerts"][0]
        assert alert["kind"] == "rss_threshold"
        assert alert["metric"] == "rss_mb"
        assert alert["value"] == 600.0
        assert alert["threshold"] == 512.0

    def test_open_fds_threshold_alert(self) -> None:
        snap = ResourceSnapshot(timestamp=102.0, rss_mb=100.0, open_fds=250, thread_count=4)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(max_open_fds=200),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is False
        assert len(result["alerts"]) == 1
        assert result["alerts"][0]["kind"] == "open_fds_threshold"
        assert result["alerts"][0]["value"] == 250

    def test_unavailable_open_fds_does_not_alert(self) -> None:
        snap = ResourceSnapshot(timestamp=102.0, rss_mb=100.0, open_fds=-1, thread_count=4)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(max_open_fds=1),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is True
        assert result["alerts"] == []

    def test_thread_count_threshold_alert(self) -> None:
        snap = ResourceSnapshot(timestamp=103.0, rss_mb=100.0, open_fds=10, thread_count=64)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(max_threads=32),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is False
        assert len(result["alerts"]) == 1
        assert result["alerts"][0]["kind"] == "thread_count_threshold"
        assert result["alerts"][0]["value"] == 64

    def test_multiple_threshold_alerts_in_single_check(self) -> None:
        snap = ResourceSnapshot(timestamp=104.0, rss_mb=2048.0, open_fds=900, thread_count=200)
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(
                max_rss_mb=1024.0, max_open_fds=512, max_threads=128
            ),
            sampler=lambda: snap,
        )

        result = wd.check_once()
        assert result["healthy"] is False
        kinds = {a["kind"] for a in result["alerts"]}
        assert kinds == {"rss_threshold", "open_fds_threshold", "thread_count_threshold"}


class TestMonotonicLeakDetection:
    def test_monotonic_rss_growth_triggers_leak_alert(self) -> None:
        # 5 strictly increasing samples: 100 -> 130 -> 160 -> 190 -> 220 (+120 MB >= 100 MB)
        samples = [
            ResourceSnapshot(timestamp=float(i), rss_mb=100.0 + i * 30.0, open_fds=20, thread_count=4)
            for i in range(5)
        ]
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(
                max_rss_mb=2000.0,
                growth_window=5,
                rss_growth_mb_threshold=100.0,
            ),
            sampler=_sequence_sampler(samples),
        )

        # First 4 samples have fewer than growth_window points -> healthy.
        for _ in range(4):
            res = wd.check_once()
            assert res["healthy"] is True

        # 5th sample completes the monotonic window -> triggers rss_leak_trend.
        res = wd.check_once()
        assert res["healthy"] is False
        assert len(res["alerts"]) == 1
        alert = res["alerts"][0]
        assert alert["kind"] == "rss_leak_trend"
        assert alert["value"] == pytest.approx(120.0)
        assert alert["window"] == 5

    def test_non_monotonic_growth_does_not_trigger_leak_alert(self) -> None:
        # Total delta is +150 MB, but sample 3 dips so it is not strictly monotonic.
        rss_values = [100.0, 150.0, 140.0, 200.0, 250.0]
        samples = [
            ResourceSnapshot(timestamp=float(i), rss_mb=v, open_fds=20, thread_count=4)
            for i, v in enumerate(rss_values)
        ]
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(
                max_rss_mb=2000.0,
                growth_window=5,
                rss_growth_mb_threshold=100.0,
            ),
            sampler=_sequence_sampler(samples),
        )

        for _ in samples:
            res = wd.check_once()
            assert res["healthy"] is True

    def test_small_monotonic_growth_below_threshold_does_not_trigger(self) -> None:
        # Strictly increasing, but total delta is only +40 MB (< 100 MB threshold).
        samples = [
            ResourceSnapshot(timestamp=float(i), rss_mb=100.0 + i * 10.0, open_fds=20, thread_count=4)
            for i in range(5)
        ]
        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(
                max_rss_mb=2000.0,
                growth_window=5,
                rss_growth_mb_threshold=100.0,
            ),
            sampler=_sequence_sampler(samples),
        )

        for _ in samples:
            res = wd.check_once()
            assert res["healthy"] is True


class TestCallbacksHistoryAndStatus:
    def test_on_alert_invoked_only_when_unhealthy_and_no_deadlock(self) -> None:
        received: list[dict[str, Any]] = []
        status_in_callback: list[dict[str, Any]] = []

        samples = [
            ResourceSnapshot(timestamp=1.0, rss_mb=100.0, open_fds=10, thread_count=4),
            ResourceSnapshot(timestamp=2.0, rss_mb=900.0, open_fds=10, thread_count=4),
        ]

        wd: ResourceWatchdog

        def _on_alert(payload: dict[str, Any]) -> None:
            received.append(payload)
            # Calling get_status()/get_history() inside on_alert must not deadlock.
            status_in_callback.append(wd.get_status())
            _ = wd.get_history()

        wd = ResourceWatchdog(
            thresholds=WatchdogThresholds(max_rss_mb=500.0),
            sampler=_sequence_sampler(samples),
            on_alert=_on_alert,
        )

        wd.check_once()
        assert len(received) == 0

        wd.check_once()
        assert len(received) == 1
        assert received[0]["healthy"] is False
        assert received[0]["alerts"][0]["kind"] == "rss_threshold"
        assert status_in_callback[0]["total_checks"] == 2
        assert status_in_callback[0]["total_alerts"] == 1

    def test_history_is_bounded_and_status_tracks_counts(self) -> None:
        counter = 0

        def _sampler() -> ResourceSnapshot:
            nonlocal counter
            counter += 1
            return ResourceSnapshot(
                timestamp=float(counter), rss_mb=50.0, open_fds=10, thread_count=2
            )

        wd = ResourceWatchdog(sampler=_sampler, history_size=3)
        for _ in range(5):
            wd.check_once()

        history = wd.get_history()
        assert len(history) == 3
        assert [h["timestamp"] for h in history] == [3.0, 4.0, 5.0]

        status = wd.get_status()
        assert status["running"] is False
        assert status["total_checks"] == 5
        assert status["total_alerts"] == 0
        assert status["history_count"] == 3
        assert status["history_size"] == 3
        assert status["last_result"]["snapshot"]["timestamp"] == 5.0


class TestBackgroundLifecycle:
    def test_start_and_stop_lifecycle(self) -> None:
        checked = threading.Event()
        calls = 0

        def _sampler() -> ResourceSnapshot:
            nonlocal calls
            calls += 1
            if calls >= 2:
                checked.set()
            return ResourceSnapshot(
                timestamp=time.time(), rss_mb=64.0, open_fds=12, thread_count=3
            )

        wd = ResourceWatchdog(sampler=_sampler)
        assert wd.is_running is False

        wd.start(interval_s=0.02)
        try:
            assert wd.is_running is True
            # Second start() call is idempotent.
            wd.start(interval_s=0.02)
            assert checked.wait(timeout=2.0), "watchdog loop did not run expected checks"
            status = wd.get_status()
            assert status["running"] is True
            assert status["interval_s"] == pytest.approx(0.02)
            assert status["total_checks"] >= 2
        finally:
            wd.stop(timeout=2.0)

        assert wd.is_running is False
        assert wd.get_status()["running"] is False
        # Calling stop() again is a safe no-op.
        wd.stop(timeout=1.0)
