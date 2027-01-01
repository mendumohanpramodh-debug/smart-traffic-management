"""Tests for the persistent single-worker subprocess upload queue."""

from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path

import pytest

from dashboard.jobs import JobManager, _recv_json, _send_json, _upload_worker_main
from tests.conftest import MODEL, page_csrf


# ---------------------------------------------------------------------------
# Top-level spawnable worker targets used by deterministic tests
# ---------------------------------------------------------------------------
def _gated_fifo_worker(config_json: str, req_conn, res_conn) -> None:
    """Spawned test worker that blocks each job on a gate file and records order."""
    cfg = json.loads(config_json)
    order_log = Path(cfg["order_log"])
    _send_json(res_conn, {"type": "ready", "pid": os.getpid()})
    try:
        while True:
            try:
                msg = _recv_json(req_conn)
            except EOFError:
                break
            if msg.get("type") == "shutdown":
                break
            if msg.get("type") != "job":
                continue

            job_id = msg["job_id"]
            payload = msg["payload"]
            started_file = Path(payload["started_file"])
            release_file = Path(payload["release_file"])

            with order_log.open("a", encoding="utf-8") as handle:
                handle.write(f"start:{payload['seq']}:{os.getpid()}\n")
            started_file.write_text(str(os.getpid()), encoding="utf-8")

            deadline = time.monotonic() + 15.0
            while not release_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)

            with order_log.open("a", encoding="utf-8") as handle:
                handle.write(f"end:{payload['seq']}:{os.getpid()}\n")
            _send_json(
                res_conn,
                {
                    "type": "result",
                    "job_id": job_id,
                    "ok": True,
                    "result": {"seq": payload["seq"], "worker_pid": os.getpid()},
                },
            )
    finally:
        for conn in (req_conn, res_conn):
            try:
                conn.close()
            except Exception:
                pass


def _counting_real_worker(config_json: str, req_conn, res_conn) -> None:
    """Wrap the real ``_upload_worker_main`` to count model loads and per-job state."""
    cfg = json.loads(config_json)
    stats_file = Path(cfg["_test_stats_file"])
    counts = {
        "pid": os.getpid(),
        "density_load_model": 0,
        "emergency_init": 0,
        "tracker_init": 0,
        "signal_init": 0,
        "violation_init": 0,
    }

    def _flush() -> None:
        stats_file.write_text(json.dumps(counts), encoding="utf-8")

    from detection.base_detector import BaseDetector
    from detection.emergency import EmergencyAccidentDetector
    from detection.tracker import SimpleTracker
    from detection.violations import ViolationDetector
    from signal_control.smart_signal import SmartSignalController

    orig_load = BaseDetector.load_model
    orig_emg = EmergencyAccidentDetector.__init__
    orig_tracker = SimpleTracker.__init__
    orig_signal = SmartSignalController.__init__
    orig_viol = ViolationDetector.__init__

    def counted_load(self, *args, **kwargs):
        counts["density_load_model"] += 1
        _flush()
        return orig_load(self, *args, **kwargs)

    def counted_emg(self, *args, **kwargs):
        counts["emergency_init"] += 1
        _flush()
        return orig_emg(self, *args, **kwargs)

    def counted_tracker(self, *args, **kwargs):
        counts["tracker_init"] += 1
        _flush()
        return orig_tracker(self, *args, **kwargs)

    def counted_signal(self, *args, **kwargs):
        counts["signal_init"] += 1
        _flush()
        return orig_signal(self, *args, **kwargs)

    def counted_viol(self, *args, **kwargs):
        counts["violation_init"] += 1
        _flush()
        return orig_viol(self, *args, **kwargs)

    BaseDetector.load_model = counted_load
    EmergencyAccidentDetector.__init__ = counted_emg
    SimpleTracker.__init__ = counted_tracker
    SmartSignalController.__init__ = counted_signal
    ViolationDetector.__init__ = counted_viol

    _upload_worker_main(config_json, req_conn, res_conn)


def _crashable_worker(config_json: str, req_conn, res_conn) -> None:
    """Spawned test worker that blocks on a marker so the parent can SIGKILL it."""
    _send_json(res_conn, {"type": "ready", "pid": os.getpid()})
    try:
        while True:
            try:
                msg = _recv_json(req_conn)
            except EOFError:
                break
            if msg.get("type") == "shutdown":
                break
            if msg.get("type") != "job":
                continue

            job_id = msg["job_id"]
            payload = msg["payload"]
            if payload.get("hang"):
                Path(payload["started_file"]).write_text(str(os.getpid()), encoding="utf-8")
                time.sleep(30.0)
            _send_json(
                res_conn,
                {
                    "type": "result",
                    "job_id": job_id,
                    "ok": True,
                    "result": {"name": payload["name"], "worker_pid": os.getpid()},
                },
            )
    finally:
        for conn in (req_conn, res_conn):
            try:
                conn.close()
            except Exception:
                pass


def _wait_until(predicate, timeout: float = 15.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_lazy_startup_json_guard_and_clean_shutdown(tmp_path):
    order_log = tmp_path / "order.log"
    jobs = JobManager(config={"order_log": str(order_log)}, worker_target=_gated_fifo_worker)
    try:
        # Worker must NOT start until the first job is submitted.
        assert jobs.worker_pid is None

        # Non-JSON-serializable payloads must be rejected before IPC.
        with pytest.raises(TypeError):
            jobs.submit("bad", {"handle": object()})
        assert jobs.worker_pid is None

        release = tmp_path / "release.flag"
        release.write_text("go", encoding="utf-8")
        job_id = jobs.submit(
            "clip.mp4",
            {"seq": 1, "started_file": str(tmp_path / "started.flag"), "release_file": str(release)},
        )
        assert _wait_until(lambda: jobs.get(job_id)["status"] == "done")
        pid = jobs.worker_pid
        assert pid is not None and pid != os.getpid()
    finally:
        jobs.shutdown()

    assert jobs.worker_pid is None
    with pytest.raises(RuntimeError):
        jobs.submit("after-shutdown", {"seq": 2})


def test_three_concurrent_uploads_run_strictly_fifo_one_at_a_time(tmp_path):
    order_log = tmp_path / "order.log"
    jobs = JobManager(config={"order_log": str(order_log)}, worker_target=_gated_fifo_worker)
    try:
        job_ids = []
        started_files = []
        release_files = []
        for idx in range(1, 4):
            sf = tmp_path / f"started_{idx}.flag"
            rf = tmp_path / f"release_{idx}.flag"
            started_files.append(sf)
            release_files.append(rf)
            job_ids.append(
                jobs.submit(
                    f"clip_{idx}.mp4",
                    {"seq": idx, "started_file": str(sf), "release_file": str(rf)},
                )
            )

        # Wait for job 1 to be running in the worker subprocess.
        assert _wait_until(lambda: started_files[0].exists()), "job 1 did not start"
        assert jobs.get(job_ids[0])["status"] == "running"
        assert jobs.get(job_ids[1])["status"] == "queued"
        assert jobs.get(job_ids[2])["status"] == "queued"

        # Release job 1 -> job 2 starts while job 3 remains queued.
        release_files[0].write_text("go", encoding="utf-8")
        assert _wait_until(lambda: jobs.get(job_ids[0])["status"] == "done")
        assert _wait_until(lambda: started_files[1].exists()), "job 2 did not start"
        assert jobs.get(job_ids[1])["status"] == "running"
        assert jobs.get(job_ids[2])["status"] == "queued"

        # Release job 2 -> job 3 starts and finishes.
        release_files[1].write_text("go", encoding="utf-8")
        assert _wait_until(lambda: jobs.get(job_ids[1])["status"] == "done")
        assert _wait_until(lambda: started_files[2].exists()), "job 3 did not start"
        release_files[2].write_text("go", encoding="utf-8")
        assert _wait_until(lambda: jobs.get(job_ids[2])["status"] == "done")

        # Verify strict FIFO non-overlapping execution on the same persistent worker PID.
        lines = order_log.read_text(encoding="utf-8").strip().splitlines()
        events = [line.split(":") for line in lines]
        assert [(kind, seq) for kind, seq, _ in events] == [
            ("start", "1"),
            ("end", "1"),
            ("start", "2"),
            ("end", "2"),
            ("start", "3"),
            ("end", "3"),
        ]
        pids = {pid for _, _, pid in events}
        assert len(pids) == 1
    finally:
        jobs.shutdown()


@pytest.mark.skipif(not MODEL.exists(), reason="model weights are not available")
def test_worker_loads_yolo_weights_once_and_reuses_across_jobs(config_dict, tiny_video, tmp_path):
    stats_file = tmp_path / "worker_stats.json"
    cfg = dict(config_dict)
    cfg["_test_stats_file"] = str(stats_file)

    jobs = JobManager(config=cfg, worker_target=_counting_real_worker)
    try:
        out1 = tmp_path / "out1.mp4"
        out2 = tmp_path / "out2.mp4"

        id1 = jobs.submit("clip1.mp4", {"input_path": str(tiny_video), "output_path": str(out1)})
        assert _wait_until(lambda: jobs.get(id1)["status"] in ("done", "error"), timeout=60.0)
        job1 = jobs.get(id1)
        assert job1["status"] == "done", job1
        pid1 = jobs.worker_pid
        assert pid1 is not None and pid1 != os.getpid()

        id2 = jobs.submit("clip2.mp4", {"input_path": str(tiny_video), "output_path": str(out2)})
        assert _wait_until(lambda: jobs.get(id2)["status"] in ("done", "error"), timeout=60.0)
        job2 = jobs.get(id2)
        assert job2["status"] == "done", job2
        pid2 = jobs.worker_pid

        assert pid1 == pid2
        assert out1.exists() and out1.stat().st_size > 0
        assert out2.exists() and out2.stat().st_size > 0

        counts = json.loads(stats_file.read_text(encoding="utf-8"))
        # Detectors are initialized ONCE at worker startup and reused across jobs.
        assert counts["density_load_model"] == 1
        assert counts["emergency_init"] == 1
        # Tracker, signal controller, and violation detector are created fresh per job.
        assert counts["tracker_init"] == 2
        assert counts["signal_init"] == 2
        assert counts["violation_init"] == 2
    finally:
        jobs.shutdown()


def test_worker_crash_marks_inflight_error_and_restarts_for_next_job(tmp_path):
    jobs = JobManager(config={}, worker_target=_crashable_worker)
    try:
        started_file = tmp_path / "crash_started.flag"
        bad_id = jobs.submit(
            "corrupted.mp4",
            {"name": "corrupted", "hang": True, "started_file": str(started_file)},
        )
        good_id = jobs.submit(
            "good.mp4",
            {"name": "good", "hang": False},
        )

        assert _wait_until(lambda: started_file.exists()), "first job never started"
        old_pid = int(started_file.read_text(encoding="utf-8").strip())
        assert jobs.get(bad_id)["status"] == "running"
        assert jobs.get(good_id)["status"] == "queued"

        # Simulate a native decoder crash (SIGKILL) mid-job.
        os.kill(old_pid, signal.SIGKILL)

        assert _wait_until(lambda: jobs.get(bad_id)["status"] in ("done", "error"), timeout=15.0)
        bad_job = jobs.get(bad_id)
        assert bad_job["status"] == "error"
        assert bad_job["error"]

        assert _wait_until(lambda: jobs.get(good_id)["status"] in ("done", "error"), timeout=15.0)
        good_job = jobs.get(good_id)
        assert good_job["status"] == "done", good_job
        assert good_job["result"]["name"] == "good"
        new_pid = good_job["result"]["worker_pid"]
        assert new_pid != old_pid
    finally:
        jobs.shutdown()


def test_offline_upload_leaves_live_system_and_sqlite_metrics_untouched(admin_client, tiny_video, app):
    system = app.extensions["traffic"]["system"]
    stats_before = system.stats()
    frame_count_before = system.frame_count
    frames_processed_before = system.frames_processed
    signals_before = system.signal_controller.get_signal_status()
    db_summary_before = system.db.summary()

    token = page_csrf(admin_client)
    with tiny_video.open("rb") as handle:
        response = admin_client.post(
            "/upload",
            data={"video": (handle, "isolated.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert response.status_code == 202
    job_id = response.json["job_id"]

    job = {}
    for _ in range(60):
        time.sleep(0.25)
        job = admin_client.get(f"/api/jobs/{job_id}").json
        if job["status"] in ("done", "error"):
            break
    assert job["status"] == "done", job

    # Live SmartTrafficManagementSystem state must be completely untouched.
    assert system.frame_count == frame_count_before
    assert system.frames_processed == frames_processed_before
    assert system.stats() == stats_before
    assert system.signal_controller.get_signal_status()["phase"] == signals_before["phase"]
    assert system.signal_controller.get_signal_status()["green_lane"] == signals_before["green_lane"]

    # SQLite lane metrics, violations, and signal events must be untouched; only uploads increased.
    db_summary_after = system.db.summary()
    assert db_summary_after["average_lane_counts"] == db_summary_before["average_lane_counts"]
    assert db_summary_after["violations"] == db_summary_before["violations"]
    assert db_summary_after["signal_changes"] == db_summary_before["signal_changes"]
    assert db_summary_after["uploads"] == db_summary_before["uploads"] + 1
