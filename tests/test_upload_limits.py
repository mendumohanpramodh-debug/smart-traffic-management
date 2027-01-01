from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from core.security import hash_password
from dashboard.app import _cleanup_output_dir, create_app
from dashboard.jobs import JobManager, JobQueueFullError, _recv_json, _send_json
from detection.emergency import EmergencyAccidentDetector
from detection.traffic_density import TrafficDensityDetector
from tests.conftest import base_config, login, page_csrf


def _gated_upload_worker(config_json: str, req_conn, res_conn) -> None:
    """Spawned worker that blocks on a gate file to test queue saturation."""
    cfg = json.loads(config_json)
    started_file = Path(cfg["_test_started_file"])
    release_file = Path(cfg["_test_release_file"])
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
            started_file.write_text(str(os.getpid()), encoding="utf-8")
            deadline = time.monotonic() + 10.0
            while not release_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            _send_json(
                res_conn,
                {
                    "type": "result",
                    "job_id": job_id,
                    "ok": True,
                    "result": {
                        "frames_total": 4,
                        "frames_processed": 2,
                        "detections_total": 0,
                        "violations_total": 0,
                        "peak_lane_counts": {},
                        "output_path": payload.get("output_path"),
                        "detector": {},
                        "last_results": {},
                    },
                },
            )
    finally:
        for conn in (req_conn, res_conn):
            try:
                conn.close()
            except Exception:
                pass


def _failing_upload_worker(config_json: str, req_conn, res_conn) -> None:
    """Spawned worker that fails every job with a simulated decode error."""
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
            _send_json(
                res_conn,
                {
                    "type": "result",
                    "job_id": msg["job_id"],
                    "ok": False,
                    "error": "simulated decode failure",
                },
            )
    finally:
        for conn in (req_conn, res_conn):
            try:
                conn.close()
            except Exception:
                pass


def _make_video(path: Path, frames: int, fps: float = 10.0) -> Path:
    width, height = 160, 120
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    assert writer.isOpened(), "video writer unavailable"
    for idx in range(frames):
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        cv2.rectangle(frame, (10 + (idx % 20) * 4, 40), (50 + (idx % 20) * 4, 80), (200, 200, 200), -1)
        writer.write(frame)
    writer.release()
    return path


def _make_app(tmp_path: Path, monkeypatch, **upload_overrides):
    cfg = base_config(tmp_path)
    cfg["uploads"].update(upload_overrides)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)
    app = create_app(config_path=str(cfg_path), start_worker=False)
    app.config.update(TESTING=True)
    return app, cfg


def _peak_interval_concurrency(intervals: list[tuple[float, float]]) -> int:
    events: list[tuple[float, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    # Process finishes before starts at identical timestamps.
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    peak = 0
    for _, delta in events:
        active += delta
        peak = max(peak, active)
    return peak


def _wait_job(client, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    job = {}
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json
        if job.get("status") in ("done", "error"):
            return job
        time.sleep(0.05)
    return job


def test_job_manager_bounds_concurrency_and_queue(tmp_path):
    started_file = tmp_path / "started.flag"
    release_file = tmp_path / "release.flag"
    jm = JobManager(
        config={
            "_test_started_file": str(started_file),
            "_test_release_file": str(release_file),
        },
        max_queue_size=1,
        worker_target=_gated_upload_worker,
    )

    try:
        j1 = jm.submit("j1", {"input_path": "a.mp4"})
        j2 = jm.submit("j2", {"input_path": "b.mp4"})
        assert jm.is_full()

        try:
            jm.submit("j3", {"input_path": "c.mp4"})
            assert False, "expected JobQueueFullError"
        except JobQueueFullError:
            pass

        deadline = time.monotonic() + 10.0
        while not started_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started_file.exists()

        release_file.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            statuses = [jm.get(j)["status"] for j in (j1, j2)]
            if all(s == "done" for s in statuses):
                break
            time.sleep(0.02)

        assert all(jm.get(j)["status"] == "done" for j in (j1, j2))
        intervals = [(jm.get(j)["started"], jm.get(j)["finished"]) for j in (j1, j2)]
        assert _peak_interval_concurrency(intervals) <= 1
        assert not jm.is_full()
    finally:
        release_file.write_text("go", encoding="utf-8")
        jm.shutdown(wait=True)


def test_concurrent_uploads_respect_max_workers_reuse_detector_and_clean_inputs(tmp_path, monkeypatch):
    app, cfg = _make_app(
        tmp_path,
        monkeypatch,
        max_workers=1,
        max_queue_size=4,
        max_frames=100,
        max_duration_seconds=60,
    )
    system = app.extensions["traffic"]["system"]
    system.db.create_user("op1", hash_password("OperatorPass!123"), "operator")
    video = _make_video(tmp_path / "clip.mp4", frames=6, fps=10.0)

    # Track any unexpected per-job detector re-instantiation.
    detector_inits = 0
    orig_density_init = TrafficDensityDetector.__init__
    orig_emergency_init = EmergencyAccidentDetector.__init__

    def count_density_init(self, *args, **kwargs):
        nonlocal detector_inits
        detector_inits += 1
        return orig_density_init(self, *args, **kwargs)

    def count_emergency_init(self, *args, **kwargs):
        nonlocal detector_inits
        detector_inits += 1
        return orig_emergency_init(self, *args, **kwargs)

    monkeypatch.setattr(TrafficDensityDetector, "__init__", count_density_init)
    monkeypatch.setattr(EmergencyAccidentDetector, "__init__", count_emergency_init)

    # Add a small delay per job so overlapping intervals would occur if concurrency were unbounded.
    orig_process = system.process_video_file

    def slow_process(*args, **kwargs):
        time.sleep(0.08)
        return orig_process(*args, **kwargs)

    monkeypatch.setattr(system, "process_video_file", slow_process)

    def upload_one(idx: int):
        c = app.test_client()
        login(c, "op1", "OperatorPass!123")
        token = page_csrf(c)
        with video.open("rb") as fh:
            resp = c.post(
                "/upload",
                data={"video": (fh, f"clip_{idx}.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        return resp.status_code, resp.get_json()

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            responses = [f.result() for f in [pool.submit(upload_one, i) for i in range(5)]]

        assert all(status == 202 for status, _ in responses), responses
        job_ids = [payload["job_id"] for _, payload in responses]

        poll_client = app.test_client()
        login(poll_client, "op1", "OperatorPass!123")
        jobs = [_wait_job(poll_client, jid) for jid in job_ids]
        assert all(j["status"] == "done" for j in jobs), jobs

        intervals = [(j["started"], j["finished"]) for j in jobs]
        assert _peak_interval_concurrency(intervals) <= 1
        assert detector_inits == 0, f"detectors were reloaded {detector_inits} times during uploads"

        uploads_dir = Path(cfg["uploads"]["dir"])
        leftover_inputs = [p for p in uploads_dir.iterdir() if not p.name.startswith(".")]
        assert leftover_inputs == [], f"leftover upload inputs found: {leftover_inputs}"
    finally:
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()


def test_upload_rejects_when_queue_is_full_and_cleans_up(tmp_path, monkeypatch):
    app, cfg = _make_app(tmp_path, monkeypatch, max_workers=1, max_queue_size=1)
    jobs_mgr = app.extensions["traffic"]["jobs"]
    video = _make_video(tmp_path / "clip.mp4", frames=4, fps=10.0)

    started_file = tmp_path / "queue_started.flag"
    release_file = tmp_path / "queue_release.flag"
    monkeypatch.setattr(jobs_mgr, "_worker_target", _gated_upload_worker)
    monkeypatch.setattr(
        jobs_mgr,
        "_config_json",
        json.dumps(
            {
                **jobs_mgr._config,
                "_test_started_file": str(started_file),
                "_test_release_file": str(release_file),
            }
        ),
    )

    client = app.test_client()
    login(client)
    token = page_csrf(client)

    try:
        with video.open("rb") as fh:
            r1 = client.post(
                "/upload",
                data={"video": (fh, "a.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert r1.status_code == 202
        deadline = time.monotonic() + 10.0
        while not started_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started_file.exists()

        with video.open("rb") as fh:
            r2 = client.post(
                "/upload",
                data={"video": (fh, "b.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert r2.status_code == 202

        with video.open("rb") as fh:
            r3 = client.post(
                "/upload",
                data={"video": (fh, "c.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert r3.status_code == 503
        assert "queue is full" in r3.json["error"]

        release_file.write_text("go", encoding="utf-8")
        j1 = _wait_job(client, r1.json["job_id"])
        j2 = _wait_job(client, r2.json["job_id"])
        assert j1["status"] == "done"
        assert j2["status"] == "done"

        uploads_dir = Path(cfg["uploads"]["dir"])
        assert [p for p in uploads_dir.iterdir() if not p.name.startswith(".")] == []
    finally:
        release_file.write_text("go", encoding="utf-8")
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()


def test_upload_enforces_max_frames_and_duration_at_probe_and_read_loop(tmp_path, monkeypatch):
    app, cfg = _make_app(tmp_path, monkeypatch, max_frames=5, max_duration_seconds=1.0)
    client = app.test_client()
    login(client)
    token = page_csrf(client)

    long_video = _make_video(tmp_path / "long.mp4", frames=12, fps=10.0)
    try:
        with long_video.open("rb") as fh:
            resp = client.post(
                "/upload",
                data={"video": (fh, "long.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert resp.status_code == 400
        assert "frame count" in resp.json["error"]
        uploads_dir = Path(cfg["uploads"]["dir"])
        assert [p for p in uploads_dir.iterdir() if not p.name.startswith(".")] == []

        # Also verify duration limit when frame count is within max_frames.
        app_uploads = app.extensions["traffic"]["config"]["uploads"]
        app_uploads["max_frames"] = 100
        app_uploads["max_duration_seconds"] = 0.5
        with long_video.open("rb") as fh:
            resp2 = client.post(
                "/upload",
                data={"video": (fh, "long_duration.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert resp2.status_code == 400
        assert "duration" in resp2.json["error"]
        assert [p for p in uploads_dir.iterdir() if not p.name.startswith(".")] == []

        # Edge case: CAP_PROP_FRAME_COUNT / CAP_PROP_FPS report 0 or negative values.
        # Probe should not falsely reject; read loop must still cap at max_frames.
        app_uploads["max_frames"] = 4
        app_uploads["max_duration_seconds"] = 60.0
        real_vc = cv2.VideoCapture

        class ZeroMetaCapture:
            def __init__(self, path):
                self._cap = real_vc(path)

            def isOpened(self):
                return self._cap.isOpened()

            def get(self, prop):
                if prop in (cv2.CAP_PROP_FRAME_COUNT, cv2.CAP_PROP_FPS):
                    return -1.0
                return self._cap.get(prop)

            def read(self):
                return self._cap.read()

            def release(self):
                return self._cap.release()

        monkeypatch.setattr(cv2, "VideoCapture", ZeroMetaCapture)
        with long_video.open("rb") as fh:
            resp3 = client.post(
                "/upload",
                data={"video": (fh, "zero_meta.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert resp3.status_code == 202, resp3.get_data(as_text=True)
        job = _wait_job(client, resp3.json["job_id"])
        assert job["status"] == "done", job
        assert job["result"]["frames_total"] == 4
        assert [p for p in uploads_dir.iterdir() if not p.name.startswith(".")] == []
    finally:
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()


def test_upload_cleans_input_even_when_processing_fails(tmp_path, monkeypatch):
    app, cfg = _make_app(tmp_path, monkeypatch)
    jobs_mgr = app.extensions["traffic"]["jobs"]
    video = _make_video(tmp_path / "clip.mp4", frames=4, fps=10.0)

    monkeypatch.setattr(jobs_mgr, "_worker_target", _failing_upload_worker)

    client = app.test_client()
    login(client)
    token = page_csrf(client)
    try:
        with video.open("rb") as fh:
            resp = client.post(
                "/upload",
                data={"video": (fh, "bad.mp4")},
                headers={"X-CSRF-Token": token},
                content_type="multipart/form-data",
            )
        assert resp.status_code == 202
        job = _wait_job(client, resp.json["job_id"])
        assert job["status"] == "error"
        assert "simulated decode failure" in job["error"]
        uploads_dir = Path(cfg["uploads"]["dir"])
        assert [p for p in uploads_dir.iterdir() if not p.name.startswith(".")] == []
    finally:
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()


def test_output_retention_cleanup_and_api_purge(tmp_path, monkeypatch):
    app, cfg = _make_app(
        tmp_path,
        monkeypatch,
        output_retention_hours=1,
        max_output_files=2,
        max_output_mb=1,
    )
    output_dir = Path(cfg["uploads"]["output_dir"])
    uploads_dir = Path(cfg["uploads"]["dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    uploads_dir.mkdir(parents=True, exist_ok=True)

    # Create .gitkeep (must never be deleted) + 4 output files (1 expired, 3 recent).
    gitkeep = output_dir / ".gitkeep"
    gitkeep.write_text("", encoding="utf-8")

    old_out = output_dir / "annotated_old.mp4"
    old_out.write_bytes(b"old")
    old_ts = time.time() - 7200
    os.utime(old_out, (old_ts, old_ts))

    recent_files = []
    for idx in range(3):
        p = output_dir / f"annotated_new_{idx}.mp4"
        p.write_bytes(b"x" * 100)
        ts = time.time() - (30 - idx * 5)
        os.utime(p, (ts, ts))
        recent_files.append(p)

    removed = _cleanup_output_dir(output_dir, cfg["uploads"], keep={recent_files[-1]})
    # 1 expired + 1 oldest exceeding max_output_files=2
    assert removed == 2
    assert gitkeep.exists()
    assert not old_out.exists()
    assert not recent_files[0].exists()
    assert recent_files[1].exists()
    assert recent_files[2].exists()

    # Verify POST /api/purge removes old uploads DB rows and old files on disk.
    system = app.extensions["traffic"]["system"]
    system.db.log_upload(
        filename="old.mp4",
        original_name="old.mp4",
        frames=5,
        detections=1,
        violations=0,
        output_path=str(old_out),
        username="admin",
    )
    with system.db._connect() as conn:
        conn.execute("UPDATE uploads SET ts=?", ("2000-01-01T00:00:00+00:00",))

    stale_output = output_dir / "annotated_ancient.mp4"
    stale_output.write_bytes(b"ancient")
    stale_upload = uploads_dir / "orphan_ancient.mp4"
    stale_upload.write_bytes(b"orphan")
    ancient_ts = time.time() - 40 * 86400
    os.utime(stale_output, (ancient_ts, ancient_ts))
    os.utime(stale_upload, (ancient_ts, ancient_ts))

    client = app.test_client()
    login(client)
    token = page_csrf(client)
    try:
        resp = client.post("/api/purge", json={"days": 30}, headers={"X-CSRF-Token": token})
        assert resp.status_code == 200
        assert resp.json["removed"] >= 1
        assert resp.json["removed_files"] >= 2
        assert system.db.recent_uploads() == []
        assert not stale_output.exists()
        assert not stale_upload.exists()
        assert gitkeep.exists()
    finally:
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()
