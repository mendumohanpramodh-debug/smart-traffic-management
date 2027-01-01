"""Tests for H.264 transcoding, Range/download serving, and rich upload results UI."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from tests.conftest import ROOT

APP_JS = ROOT / "dashboard" / "static" / "js" / "app.js"
UPLOAD_JS = ROOT / "dashboard" / "static" / "js" / "upload.js"


def test_dockerfile_installs_ffmpeg():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ffmpeg" in dockerfile


def test_process_video_file_transcodes_to_h264_when_ffmpeg_available(system, tiny_video, tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    output_path = output_dir / "annotated_clip.mp4"
    captured_cmd: list[str] = []

    monkeypatch.setattr("main.shutil.which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)

    def fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        tmp_target = Path(cmd[-1])
        assert tmp_target.parent == output_dir, "temporary transcode file must stay in output_dir"
        tmp_target.write_bytes(b"\x00\x00\x00\x18ftypisom-h264-payload")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("main.subprocess.run", fake_run)

    summary = system.process_video_file(str(tiny_video), str(output_path), detection_interval=2)
    assert summary["playable_in_browser"] is True
    assert summary["video_codec"] == "h264"
    assert output_path.exists()
    assert output_path.read_bytes() == b"\x00\x00\x00\x18ftypisom-h264-payload"

    assert "-c:v" in captured_cmd and "libx264" in captured_cmd
    assert "-pix_fmt" in captured_cmd and "yuv420p" in captured_cmd
    assert "-movflags" in captured_cmd and "+faststart" in captured_cmd

    # No temporary transcode files left behind in output_dir.
    assert [p.name for p in output_dir.iterdir()] == ["annotated_clip.mp4"]


def test_process_video_file_falls_back_when_ffmpeg_missing(system, tiny_video, tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    output_path = output_dir / "annotated_clip.mp4"

    monkeypatch.setattr("main.shutil.which", lambda _name: None)

    summary = system.process_video_file(str(tiny_video), str(output_path), detection_interval=2)
    assert summary["playable_in_browser"] is False
    assert summary["video_codec"] == "mp4v"
    assert output_path.exists() and output_path.stat().st_size > 0
    assert [p.name for p in output_dir.iterdir()] == ["annotated_clip.mp4"]


def test_process_video_file_falls_back_and_cleans_temp_when_ffmpeg_fails(system, tiny_video, tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    output_path = output_dir / "annotated_clip.mp4"

    monkeypatch.setattr("main.shutil.which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)

    def failing_run(cmd, **kwargs):
        tmp_target = Path(cmd[-1])
        # Simulate partial temporary file written before failure.
        tmp_target.write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="encoder error")

    monkeypatch.setattr("main.subprocess.run", failing_run)

    summary = system.process_video_file(str(tiny_video), str(output_path), detection_interval=2)
    assert summary["playable_in_browser"] is False
    assert summary["video_codec"] == "mp4v"
    assert output_path.exists() and output_path.stat().st_size > 0
    # Partial temporary file must be deleted in finally.
    assert [p.name for p in output_dir.iterdir()] == ["annotated_clip.mp4"]


def test_process_video_file_falls_back_when_ffmpeg_raises(system, tiny_video, tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    output_path = output_dir / "annotated_clip.mp4"

    monkeypatch.setattr("main.shutil.which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)

    def raising_run(cmd, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr("main.subprocess.run", raising_run)

    summary = system.process_video_file(str(tiny_video), str(output_path), detection_interval=2)
    assert summary["playable_in_browser"] is False
    assert summary["video_codec"] == "mp4v"
    assert output_path.exists() and output_path.stat().st_size > 0


def test_output_route_supports_range_seeking_and_download_attachment(admin_client, app):
    output_dir = Path(app.extensions["traffic"]["config"]["uploads"]["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    clip = output_dir / "annotated_sample.mp4"
    payload = b"0123456789abcdef" * 8
    clip.write_bytes(payload)

    # Inline playback response with mimetype=video/mp4 and Range support.
    inline = admin_client.get("/output/annotated_sample.mp4")
    assert inline.status_code == 200
    assert inline.mimetype == "video/mp4"
    assert "attachment" not in inline.headers.get("Content-Disposition", "")
    assert inline.headers.get("Accept-Ranges") == "bytes"

    # Conditional Range request for inline video seeking.
    partial = admin_client.get("/output/annotated_sample.mp4", headers={"Range": "bytes=0-15"})
    assert partial.status_code == 206
    assert partial.mimetype == "video/mp4"
    assert partial.data == payload[:16]
    assert partial.headers.get("Content-Range", "").startswith("bytes 0-15/")

    # Explicit attachment download via ?download=1.
    download = admin_client.get("/output/annotated_sample.mp4?download=1")
    assert download.status_code == 200
    assert download.mimetype == "video/mp4"
    disposition = download.headers.get("Content-Disposition", "")
    assert "attachment" in disposition
    assert "annotated_sample.mp4" in disposition
    assert download.data == payload


def _run_upload_js(job_result: dict) -> dict:
    node = shutil.which("node")
    assert node, "node is required to execute upload.js in unit tests"

    harness = r"""
const fs = require("fs");
const vm = require("vm");

const [appPath, uploadPath, resultJson] = process.argv.slice(1);
const jobResult = JSON.parse(resultJson);
const announcements = [];

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach(c => set.add(c)); },
    remove(...cls) { cls.forEach(c => set.delete(c)); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) set.delete(c); else set.add(c);
      } else if (force) set.add(c); else set.delete(c);
    },
    contains(c) { return set.has(c); },
    toArray() { return Array.from(set); },
  };
}

function makeNode(id, initial = {}) {
  const attrs = {};
  return Object.assign(
    {
      id,
      innerHTML: "",
      textContent: "",
      className: "",
      href: "#",
      src: "",
      disabled: false,
      style: {},
      files: [{ name: "clip.mp4", size: 2048000 }],
      classList: makeClassList(initial.classes || []),
      children: [],
      listeners: {},
      loadCount: 0,
      pauseCount: 0,
      appendChild(child) { this.children.push(child); return child; },
      addEventListener(type, fn) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(fn);
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
      removeAttribute(k) {
        delete attrs[k];
        if (k === "src") this.src = "";
      },
      querySelector(sel) {
        if (sel === ".density-track") {
          if (!this._track) this._track = makeNode(id + "-track");
          return this._track;
        }
        if (sel === ".density-fill") {
          if (!this._fill) this._fill = makeNode(id + "-fill");
          return this._fill;
        }
        return null;
      },
      load() { this.loadCount += 1; },
      pause() { this.pauseCount += 1; },
    },
    initial
  );
}

const elements = {
  "upload-form": makeNode("upload-form"),
  "video-input": makeNode("video-input"),
  "dropzone": makeNode("dropzone"),
  "file-name": makeNode("file-name"),
  "upload-button": makeNode("upload-button"),
  "upload-status": makeNode("upload-status"),
  "progress-wrap": makeNode("progress-wrap", { classes: ["hidden"] }),
  "progress-bar": makeNode("progress-bar"),
  "upload-error": makeNode("upload-error", { classes: ["hidden"] }),
  "result-panel": makeNode("result-panel", { classes: ["hidden"] }),
  "result-heading": makeNode("result-heading", { textContent: "Analysis complete" }),
  "result-name": makeNode("result-name", { classes: ["hidden"] }),
  "result-detector": makeNode("result-detector", { classes: ["hidden"] }),
  "result-detector-dot": makeNode("result-detector-dot"),
  "result-detector-text": makeNode("result-detector-text"),
  "result-detector-warning": makeNode("result-detector-warning", { classes: ["hidden"] }),
  "result-video-wrap": makeNode("result-video-wrap"),
  "result-video": makeNode("result-video"),
  "result-playback-note": makeNode("result-playback-note", { classes: ["hidden"] }),
  "result-unavailable": makeNode("result-unavailable", { classes: ["hidden"] }),
  "result-download": makeNode("result-download"),
  "result-link": makeNode("result-link"),
  "result-lanes-section": makeNode("result-lanes-section", { classes: ["hidden"] }),
  "res-peak-lanes": makeNode("res-peak-lanes"),
  "res-frames": makeNode("res-frames"),
  "res-processed": makeNode("res-processed"),
  "res-detections": makeNode("res-detections"),
  "res-violations": makeNode("res-violations"),
  "live-region-polite": makeNode("live-region-polite"),
  "live-region-assertive": makeNode("live-region-assertive"),
};

let pendingTimers = [];
let nextTimerId = 1;

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
}

class FakeXMLHttpRequest {
  constructor() {
    this.listeners = {};
    this.upload = {
      addEventListener() {},
    };
    this.status = 0;
    this.responseText = "";
  }
  open(method, url) {
    this.method = method;
    this.url = url;
  }
  setRequestHeader() {}
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  send() {
    this.status = 202;
    this.responseText = JSON.stringify({ job_id: "job-1" });
    (this.listeners["load"] || []).forEach((fn) => fn());
  }
}

const sandbox = {
  window: { location: { pathname: "/upload", href: "" } },
  document: {
    querySelector(sel) {
      if (sel === 'meta[name="csrf-token"]') return { content: "csrf-test" };
      return null;
    },
    getElementById(id) { return elements[id] || null; },
    createElement(tag) { return makeNode(tag); },
  },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXMLHttpRequest,
  fetch: async (url) => {
    if (url === "/api/jobs") {
      return { ok: true, status: 200, json: async () => ({ jobs: [] }) };
    }
    if (url === "/upload") {
      return { ok: true, status: 202, json: async () => ({ job_id: "job-1" }) };
    }
    if (url === "/api/jobs/job-1") {
      return { ok: true, status: 200, json: async () => ({ id: "job-1", name: "sample.mp4", status: "done", result: jobResult }) };
    }
    throw new Error("unexpected fetch: " + url);
  },
  setInterval() { return 1; },
  clearInterval() {},
  setTimeout(fn) {
    const id = nextTimerId++;
    pendingTimers.push({ id, fn });
    return id;
  },
  clearTimeout(id) {
    pendingTimers = pendingTimers.filter((t) => t.id !== id);
  },
  console,
  encodeURIComponent,
};
sandbox.globalThis = sandbox;
sandbox.window.document = sandbox.document;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: appPath });

const origAnnounce = sandbox.window.Traffic.announce;
sandbox.window.Traffic.announce = function (message, priority, options) {
  announcements.push({ message, priority, options });
  return origAnnounce(message, priority, options);
};

vm.runInContext(fs.readFileSync(uploadPath, "utf8"), sandbox, { filename: uploadPath });

(async () => {
  const submitHandlers = elements["upload-form"].listeners["submit"] || [];
  for (const fn of submitHandlers) {
    await fn({ preventDefault() {} });
  }
  while (pendingTimers.length > 0) {
    const batch = pendingTimers.splice(0, pendingTimers.length);
    for (const timer of batch) {
      await timer.fn();
    }
  }
  const peakRows = elements["res-peak-lanes"].children.map((row) => ({
    html: row.innerHTML,
    fillWidth: row._fill ? row._fill.style.width : null,
    valueNow: row._track ? row._track.getAttribute("aria-valuenow") : null,
  }));
  process.stdout.write(JSON.stringify({
    resultHidden: elements["result-panel"].classList.contains("hidden"),
    heading: elements["result-heading"].textContent,
    detectorHidden: elements["result-detector"].classList.contains("hidden"),
    detectorText: elements["result-detector-text"].textContent,
    detectorDot: elements["result-detector-dot"].className,
    warningHidden: elements["result-detector-warning"].classList.contains("hidden"),
    warningText: elements["result-detector-warning"].textContent,
    videoWrapHidden: elements["result-video-wrap"].classList.contains("hidden"),
    videoSrc: elements["result-video"].src,
    playbackNoteHidden: elements["result-playback-note"].classList.contains("hidden"),
    downloadHref: elements["result-download"].href,
    openHref: elements["result-link"].href,
    lanesHidden: elements["result-lanes-section"].classList.contains("hidden"),
    peakRows,
    kpis: {
      frames: elements["res-frames"].textContent,
      processed: elements["res-processed"].textContent,
      detections: elements["res-detections"].textContent,
      violations: elements["res-violations"].textContent,
    },
    announcements,
  }));
})();
"""
    proc = subprocess.run(
        [node, "-e", harness, str(APP_JS), str(UPLOAD_JS), json.dumps(job_result)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def test_upload_js_renders_inline_player_peak_lanes_and_detector_pill():
    state = _run_upload_js(
        {
            "frames_total": 750,
            "frames_processed": 375,
            "detections_total": 1284,
            "violations_total": 3,
            "output_url": "/output/annotated_clip.mp4",
            "playable_in_browser": True,
            "video_codec": "h264",
            "peak_lane_counts": {"north": 12, "south": 8, "east": 5, "west": 14},
            "detector": {"available": True, "name": "yolo11m.pt", "device": "cpu", "error": ""},
        }
    )

    assert state["resultHidden"] is False
    assert state["heading"] == "Analysis complete"
    assert state["videoWrapHidden"] is False
    assert state["videoSrc"] == "/output/annotated_clip.mp4"
    assert state["playbackNoteHidden"] is True
    assert state["downloadHref"] == "/output/annotated_clip.mp4?download=1"
    assert state["openHref"] == "/output/annotated_clip.mp4"
    assert state["detectorHidden"] is False
    assert "yolo11m.pt" in state["detectorText"]
    assert "cpu" in state["detectorText"]
    assert state["detectorDot"] == "dot live"
    assert state["warningHidden"] is True
    assert state["lanesHidden"] is False
    assert len(state["peakRows"]) == 4
    assert any("north" in row["html"] and "12 vehicles" in row["html"] for row in state["peakRows"])
    assert any("west" in row["html"] and "14 vehicles" in row["html"] for row in state["peakRows"])
    assert state["announcements"][-1]["priority"] == "polite"
    assert "Analysis complete" in state["announcements"][-1]["message"]


def test_upload_js_shows_warning_banner_when_detector_offline():
    state = _run_upload_js(
        {
            "frames_total": 100,
            "frames_processed": 50,
            "detections_total": 0,
            "violations_total": 0,
            "output_url": "/output/annotated_clip.mp4",
            "playable_in_browser": True,
            "peak_lane_counts": {"north": 0, "south": 0},
            "detector": {
                "available": False,
                "name": "yolo11m.pt",
                "device": "cpu",
                "error": "no model file found at models/yolo11m.pt",
            },
        }
    )

    assert state["resultHidden"] is False
    assert state["heading"] == "Analysis completed without vehicle detection"
    assert state["warningHidden"] is False
    assert "no model file found at models/yolo11m.pt" in state["warningText"]
    assert state["detectorDot"] == "dot down"
    assert state["announcements"][-1]["priority"] == "assertive"
    assert "Analysis completed without vehicle detection" in state["announcements"][-1]["message"]
    assert "no model file found" in state["announcements"][-1]["message"]


def test_upload_js_hides_video_player_when_not_playable_in_browser():
    state = _run_upload_js(
        {
            "frames_total": 40,
            "frames_processed": 20,
            "detections_total": 15,
            "violations_total": 0,
            "output_url": "/output/annotated_clip.mp4",
            "playable_in_browser": False,
            "video_codec": "mp4v",
            "peak_lane_counts": {"north": 4},
            "detector": {"available": True, "name": "yolo11n.pt", "device": "cpu", "error": ""},
        }
    )

    assert state["resultHidden"] is False
    assert state["videoWrapHidden"] is True
    assert state["videoSrc"] == ""
    assert state["playbackNoteHidden"] is False
    assert state["downloadHref"] == "/output/annotated_clip.mp4?download=1"
    assert state["openHref"] == "/output/annotated_clip.mp4"
