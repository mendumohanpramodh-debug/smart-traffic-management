"""Tests for persistent SQLite job queue, cancellation, upload history, CSV exports, H.264 output, and upload.js."""

from __future__ import annotations

import csv
import io
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from core.db import Database
from core.security import hash_password
from dashboard.app import create_app
from dashboard.jobs import JobManager
from main import SmartTrafficManagementSystem
from tests.conftest import ROOT, base_config, login, page_csrf


def _make_video(path: Path, frames: int = 12, fps: float = 10.0) -> Path:
    width, height = 160, 120
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    assert writer.isOpened(), "video writer unavailable"
    for idx in range(frames):
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        cv2.rectangle(frame, (10 + (idx % 15) * 4, 40), (50 + (idx % 15) * 4, 80), (200, 200, 200), -1)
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
    return app, cfg, cfg_path


def test_db_migrates_legacy_uploads_table_idempotently(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            filename TEXT NOT NULL,
            original_name TEXT,
            frames INTEGER,
            detections INTEGER,
            violations INTEGER,
            output_path TEXT,
            username TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO uploads (ts, filename, original_name, frames, detections, violations, output_path, username) "
        "VALUES ('2026-01-01T00:00:00+00:00', 'old.mp4', 'old.mp4', 100, 12, 1, '/tmp/old.mp4', 'admin')"
    )
    conn.commit()
    conn.close()

    # First init migrates uploads and creates jobs table without losing existing rows.
    db = Database(db_path)
    uploads = db.recent_uploads()
    assert len(uploads) == 1
    assert uploads[0]["original_name"] == "old.mp4"
    assert uploads[0]["peak_lane_counts"] == {}

    new_id = db.log_upload(
        filename="new.mp4",
        original_name="morning_rush.mp4",
        frames=240,
        detections=42,
        violations=2,
        output_path="/tmp/new.mp4",
        username="operator1",
        peak_lane_counts={"north": 14, "south": 11, "east": 9, "west": 6},
    )
    fetched = db.get_upload(new_id)
    assert fetched is not None
    assert fetched["peak_lane_counts"] == {"north": 14, "south": 11, "east": 9, "west": 6}
    assert db.get_upload(999999) is None
    db.close()

    # Second init is idempotent.
    db2 = Database(db_path)
    assert db2.get_upload(new_id)["peak_lane_counts"]["north"] == 14
    db2.close()


def test_job_manager_persists_jobs_and_recovers_stale_on_startup(tmp_path):
    db = Database(tmp_path / "traffic.db")
    db.create_job("stale_q", "queued.mp4", status="queued", frames_total=100, username="op")
    db.create_job("stale_r", "running.mp4", status="running", frames_total=200, username="op")
    db.create_job("done_1", "finished.mp4", status="done", frames_processed=50, frames_total=50, username="op")

    jm = JobManager(db=db)
    try:
        q_job = jm.get("stale_q")
        r_job = jm.get("stale_r")
        d_job = jm.get("done_1")
        assert q_job["status"] == "error"
        assert q_job["finished"] is not None
        assert r_job["status"] == "error"
        assert r_job["finished"] is not None
        assert d_job["status"] == "done"

        listed_ids = {j["id"] for j in jm.list()}
        assert {"stale_q", "stale_r", "done_1"}.issubset(listed_ids)
    finally:
        jm.shutdown(wait=True)
        db.close()


def test_process_video_file_progress_and_early_cancellation(tmp_path):
    cfg = base_config(tmp_path)
    system = SmartTrafficManagementSystem(config=cfg, setup_logs=False, persist=False)
    video = _make_video(tmp_path / "clip.mp4", frames=20, fps=10.0)
    out_path = tmp_path / "out.mp4"

    progress_updates: list[tuple[int, int]] = []
    cancel_event = threading.Event()

    def on_progress(done: int, total: int):
        progress_updates.append((done, total))
        if done >= 3:
            cancel_event.set()

    result = system.process_video_file(
        str(video),
        str(out_path),
        progress_callback=on_progress,
        cancel_event=cancel_event,
    )
    assert result["cancelled"] is True
    assert result["frames_total"] < 20
    assert any(total == 20 for _, total in progress_updates)
    assert not out_path.exists(), "partial output file must be removed on cancellation"


def test_process_video_file_h264_ffmpeg_fallback_and_mp4v_warning(tmp_path, monkeypatch):
    cfg = base_config(tmp_path)
    system = SmartTrafficManagementSystem(config=cfg, setup_logs=False, persist=False)
    video = _make_video(tmp_path / "clip.mp4", frames=6, fps=10.0)

    # Force OpenCV writer helper to fall back to mp4v so we test ffmpeg & mp4v fallback paths deterministically.
    real_vw = cv2.VideoWriter

    def fake_open_writer(output_path: Path, fps: float, size: tuple[int, int]):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        return real_vw(str(output_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size), "mp4v"

    monkeypatch.setattr(SmartTrafficManagementSystem, "_open_output_writer", staticmethod(fake_open_writer))

    # Case 1: ffmpeg available and succeeds -> H.264 with faststart, no warning.
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"ftypisom-h264-test-payload")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)

    out_h264 = tmp_path / "out_h264.mp4"
    res_h264 = system.process_video_file(str(video), str(out_h264))
    assert res_h264["codec"] == "h264"
    assert res_h264["browser_playable"] is True
    assert res_h264["codec_warning"] is None
    assert captured_cmds
    assert "-c:v" in captured_cmds[0] and "libx264" in captured_cmds[0]
    assert "-pix_fmt" in captured_cmds[0] and "yuv420p" in captured_cmds[0]
    assert "-movflags" in captured_cmds[0] and "+faststart" in captured_cmds[0]

    # Case 2: ffmpeg unavailable -> mp4v last resort with warning flag.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    out_mp4v = tmp_path / "out_mp4v.mp4"
    res_mp4v = system.process_video_file(str(video), str(out_mp4v))
    assert res_mp4v["codec"] == "mp4v"
    assert res_mp4v["browser_playable"] is False
    assert res_mp4v["codec_warning"]
    assert out_mp4v.exists()


def test_api_jobs_cancel_rbac_csrf_audit_and_csv_sanitization(tmp_path, monkeypatch):
    app, cfg, cfg_path = _make_app(tmp_path, monkeypatch, max_workers=1, max_queue_size=4)
    system = app.extensions["traffic"]["system"]
    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    system.db.create_user("op1", hash_password("OperatorPass!123"), "operator")

    # Seed a completed upload with spreadsheet formula-injection characters in original_name & username.
    out_dir = Path(cfg["uploads"]["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "annotated_formula.mp4"
    out_file.write_bytes(b"mp4bytes")
    upload_id = system.db.log_upload(
        filename="abc_formula.mp4",
        original_name="=CMD('calc').mp4",
        frames=120,
        detections=35,
        violations=3,
        output_path=str(out_file),
        username="+operator",
        peak_lane_counts={"north": 14, "south": 8},
    )

    try:
        # Viewer is denied all new job/upload endpoints.
        viewer = app.test_client()
        login(viewer, "viewer1", "ViewerPass!123")
        v_csrf = page_csrf(viewer)
        assert viewer.get("/api/jobs").status_code == 403
        assert viewer.post("/api/jobs/nonexistent/cancel", headers={"X-CSRF-Token": v_csrf}).status_code == 403
        assert viewer.get("/api/uploads").status_code == 403
        assert viewer.get(f"/api/uploads/{upload_id}/report.csv").status_code == 403

        # Operator can list uploads and download sanitized CSV report.
        op = app.test_client()
        login(op, "op1", "OperatorPass!123")
        op_csrf = page_csrf(op)

        uploads_resp = op.get("/api/uploads")
        assert uploads_resp.status_code == 200
        items = uploads_resp.json["uploads"]
        assert len(items) == 1
        assert items[0]["peak_lane_counts"] == {"north": 14, "south": 8}
        assert items[0]["output_url"] == "/output/annotated_formula.mp4"
        assert items[0]["output_available"] is True
        assert items[0]["report_url"] == f"/api/uploads/{upload_id}/report.csv"

        csv_resp = op.get(f"/api/uploads/{upload_id}/report.csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["Content-Type"]
        assert "attachment" in csv_resp.headers["Content-Disposition"]
        rows = list(csv.reader(io.StringIO(csv_resp.get_data(as_text=True))))
        assert rows[0] == [
            "id",
            "timestamp",
            "original_name",
            "filename",
            "username",
            "frames",
            "detections",
            "violations",
            "peak_north",
            "peak_south",
        ]
        assert rows[1][2] == "'=CMD('calc').mp4"
        assert rows[1][4] == "'+operator"
        assert rows[1][8] == "14"
        assert rows[1][9] == "8"

        # CSRF required on cancel endpoint.
        assert op.post("/api/jobs/nonexistent/cancel").status_code == 403
        assert op.post("/api/jobs/nonexistent/cancel", headers={"X-CSRF-Token": op_csrf}).status_code == 404

        # Live cancellation of a running upload job.
        video = _make_video(tmp_path / "slow.mp4", frames=30, fps=10.0)
        started = threading.Event()
        orig_process = system.process_video_file

        def slow_process(*args, **kwargs):
            started.set()
            cancel_ev = kwargs.get("cancel_event")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel_ev is not None and cancel_ev.is_set():
                    return orig_process(*args, **kwargs)
                time.sleep(0.02)
            return orig_process(*args, **kwargs)

        monkeypatch.setattr(system, "process_video_file", slow_process)

        with video.open("rb") as fh:
            up_resp = op.post(
                "/upload",
                data={"video": (fh, "slow.mp4")},
                headers={"X-CSRF-Token": op_csrf},
                content_type="multipart/form-data",
            )
        assert up_resp.status_code == 202
        job_id = up_resp.json["job_id"]
        assert started.wait(timeout=3.0)

        cancel_resp = op.post(f"/api/jobs/{job_id}/cancel", headers={"X-CSRF-Token": op_csrf})
        assert cancel_resp.status_code == 200

        # Wait briefly for cancellation to settle in SQLite (< 2s requirement).
        deadline = time.monotonic() + 2.0
        final_job = {}
        while time.monotonic() < deadline:
            final_job = op.get(f"/api/jobs/{job_id}").json
            if final_job.get("status") == "cancelled":
                break
            time.sleep(0.05)
        assert final_job["status"] == "cancelled", final_job

        # Audit log records the cancellation event.
        audits = system.db.recent_audit(20)
        assert any(a["action"] == "job_cancel" and job_id in (a["detail"] or "") for a in audits)

        # GET /api/jobs lists the cancelled job.
        jobs_resp = op.get("/api/jobs")
        assert jobs_resp.status_code == 200
        assert any(j["id"] == job_id and j["status"] == "cancelled" for j in jobs_resp.json["jobs"])
    finally:
        app.extensions["traffic"]["jobs"].shutdown(wait=True)
        app.extensions["traffic"]["worker"].stop()

    # Completed uploads persist across server restarts.
    app2 = create_app(config_path=str(cfg_path), start_worker=False)
    app2.config.update(TESTING=True)
    try:
        c2 = app2.test_client()
        login(c2, "op1", "OperatorPass!123")
        r2 = c2.get("/api/uploads")
        assert r2.status_code == 200
        assert len(r2.json["uploads"]) == 1
        assert r2.json["uploads"][0]["peak_lane_counts"] == {"north": 14, "south": 8}
    finally:
        app2.extensions["traffic"]["jobs"].shutdown(wait=True)
        app2.extensions["traffic"]["worker"].stop()


def test_upload_js_reconnects_retries_transient_errors_and_renders_peak_counts():
    node = shutil.which("node")
    assert node, "node is required to execute upload.js unit test"

    app_js = ROOT / "dashboard" / "static" / "js" / "app.js"
    upload_js = ROOT / "dashboard" / "static" / "js" / "upload.js"

    harness = r"""
const fs = require("fs");
const vm = require("vm");

const [appPath, uploadPath] = process.argv.slice(1);

function makeEl(id = "") {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  return {
    id,
    innerHTML: "",
    textContent: "",
    className: "",
    href: "",
    src: "",
    disabled: false,
    dataset: {},
    style: {},
    files: [],
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] !== undefined ? attrs[k] : (k === "src" ? this.src : null); },
    removeAttribute(k) { delete attrs[k]; if (k === "src") this.src = ""; },
    hasAttribute(k) { return attrs[k] !== undefined; },
    addEventListener(type, fn) {
      listeners[type] = listeners[type] || [];
      listeners[type].push(fn);
    },
    closest() { return null; },
    querySelectorAll() { return []; },
    load() {},
    _attrs: attrs,
    _classes: classes,
  };
}

const ids = [
  "upload-form", "video-input", "dropzone", "file-name", "upload-button",
  "active-job-bar", "job-status-dot", "upload-status", "progress-pct",
  "cancel-job-btn", "progress-wrap", "progress-bar", "upload-error",
  "analysis-empty", "result-panel", "res-heading", "res-clip-name",
  "res-frames", "res-processed", "res-detections", "res-violations",
  "peak-lane-bars", "result-csv-link", "result-link", "result-video",
  "video-placeholder", "review-badge", "review-meta", "codec-warning",
  "uploads-count", "uploads-tbody", "live-region-polite", "live-region-assertive",
];
const elements = {};
for (const id of ids) elements[id] = makeEl(id);

let pollAttempts = 0;
const scheduledDelays = [];
const pendingTimers = [];

const sandbox = {
  window: { location: { pathname: "/upload", href: "/upload" } },
  document: {
    querySelector(sel) {
      if (sel === 'meta[name="csrf-token"]') return { content: "csrf-123" };
      return null;
    },
    getElementById(id) {
      return elements[id] || null;
    },
  },
  fetch(url) {
    if (url === "/api/jobs") {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          jobs: [{
            id: "job-active-1",
            name: "intersection_peak_0830.mp4",
            status: pollAttempts >= 3 ? "done" : "running",
            upload_id: pollAttempts >= 3 ? 8 : null,
            created: 1700000000,
            frames_processed: pollAttempts >= 3 ? 3000 : 1920,
            frames_total: 3000,
          }],
        }),
      });
    }
    if (url === "/api/uploads") {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          uploads: [{
            id: 7,
            ts: "2026-12-24T07:52:00+00:00",
            original_name: "morning_rush.mp4",
            frames: 2400,
            detections: 418,
            violations: 6,
            peak_lane_counts: { north: 14, south: 11, east: 9, west: 6 },
            output_url: "/output/annotated_morning_rush.mp4",
            output_available: true,
            report_url: "/api/uploads/7/report.csv",
          }],
        }),
      });
    }
    if (url === "/api/jobs/job-active-1") {
      pollAttempts += 1;
      if (pollAttempts <= 2) {
        return Promise.reject(new Error("transient network error"));
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          id: "job-active-1",
          name: "intersection_peak_0830.mp4",
          status: "done",
          upload_id: 8,
          frames_processed: 3000,
          frames_total: 3000,
          result: {
            original_name: "intersection_peak_0830.mp4",
            frames_total: 3000,
            frames_processed: 3000,
            detections_total: 500,
            violations_total: 5,
            peak_lane_counts: { north: 18, south: 12 },
            output_url: "/output/annotated_peak.mp4",
            report_url: "/api/uploads/8/report.csv",
          },
        }),
      });
    }
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  },
  setTimeout(fn, ms) {
    if (ms >= 500) {
      scheduledDelays.push(ms);
      pendingTimers.push(fn);
    }
    return pendingTimers.length;
  },
  clearTimeout() {},
  encodeURIComponent,
  Promise,
  Set,
  Array,
  Object,
  Number,
  String,
  Boolean,
  Error,
  Math,
  Date,
  isNaN,
  JSON,
};
sandbox.globalThis = sandbox;

vm.runInNewContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: appPath });
vm.runInNewContext(fs.readFileSync(uploadPath, "utf8"), sandbox, { filename: uploadPath });

async function drain() {
  for (let i = 0; i < 4; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

(async () => {
  await drain();
  const reconnectedPct = elements["progress-wrap"]._attrs["aria-valuenow"];
  const reconnectedStatus = elements["upload-status"].textContent;

  // Trigger 3 poll ticks: 2 consecutive failures (must retry with backoff) then 1 success.
  for (let i = 0; i < 3; i++) {
    const fn = pendingTimers.shift();
    if (fn) {
      fn();
      await drain();
    }
  }

  process.stdout.write(JSON.stringify({
    reconnectedPct,
    reconnectedStatus,
    pollAttempts,
    scheduledDelays,
    errorText: elements["upload-error"].textContent,
    finalStatus: elements["upload-status"].textContent,
    peakHtml: elements["peak-lane-bars"].innerHTML,
    videoSrc: elements["result-video"].src,
    csvHref: elements["result-csv-link"].href,
    tableHtml: elements["uploads-tbody"].innerHTML,
  }));
})();
"""

    proc = subprocess.run(
        [node, "-e", harness, str(app_js), str(upload_js)],
        check=True,
        capture_output=True,
        text=True,
    )
    out = json.loads(proc.stdout)
    assert out["reconnectedPct"] == "64", out
    assert "1,920 / 3,000" in out["reconnectedStatus"], out
    assert out["pollAttempts"] == 3, out
    # Initial 1000ms, retry 1 -> 1000ms, retry 2 -> 2000ms (exponential backoff)
    assert out["scheduledDelays"][:3] == [1000, 1000, 2000], out
    assert out["errorText"] == "", out
    assert out["finalStatus"] == "Complete", out
    assert "North" in out["peakHtml"] and "18" in out["peakHtml"], out
    assert out["videoSrc"] == "/output/annotated_peak.mp4", out
    assert out["csvHref"] == "/api/uploads/8/report.csv", out
    assert "morning_rush.mp4" in out["tableHtml"], out
