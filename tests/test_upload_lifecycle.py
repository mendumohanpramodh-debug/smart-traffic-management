"""End-to-end video upload and background job lifecycle tests.

Exercises ``/upload``, ``/api/jobs/<job_id>``, and ``/output/<name>`` in
``dashboard/app.py`` together with ``JobManager`` in ``dashboard/jobs.py``
without requiring YOLO model weights or modifying production code.
"""

from __future__ import annotations

import io
import shutil
import threading
import time
from pathlib import Path

import pytest

from core.security import hash_password
from dashboard.jobs import TERMINAL
from tests.conftest import login, page_csrf


def _poll_job(client, job_id: str, *, timeout: float = 5.0, interval: float = 0.02) -> dict:
    """Poll ``/api/jobs/<job_id>`` until the job reaches a terminal state."""
    deadline = time.monotonic() + timeout
    last_payload: dict = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200, resp.get_data(as_text=True)
        last_payload = resp.get_json()
        if last_payload.get("status") in TERMINAL:
            return last_payload
        time.sleep(interval)
    pytest.fail(f"job {job_id!r} did not reach a terminal state within {timeout}s; last={last_payload!r}")


def _install_fast_processor(
    app,
    monkeypatch,
    *,
    started_event: threading.Event | None = None,
    release_event: threading.Event | None = None,
    error: Exception | None = None,
    calls: list[tuple[str, str | None]] | None = None,
) -> None:
    """Replace ``system.process_video_file`` with a fast, deterministic stub."""
    system = app.extensions["traffic"]["system"]

    def fake_process_video_file(
        video_path: str,
        output_path: str | None = None,
        *,
        max_frames: int | None = None,
        detection_interval: int | None = None,
    ) -> dict:
        if calls is not None:
            calls.append((video_path, output_path))
        if started_event is not None:
            started_event.set()
        if release_event is not None:
            assert release_event.wait(timeout=5.0), "timed out waiting for release_event"
        if error is not None:
            raise error
        if output_path:
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(video_path, out)
        return {
            "frames_total": 8,
            "frames_processed": 4,
            "detections_total": 3,
            "violations_total": 1,
            "peak_lane_counts": {"north": 2, "south": 1, "east": 0, "west": 0},
            "output_path": output_path,
            "detector": {"name": "stub", "available": True},
            "last_results": {},
        }

    monkeypatch.setattr(system, "process_video_file", fake_process_video_file)


# ---------------------------------------------------------------------------
# Authentication, role enforcement, and CSRF protection
# ---------------------------------------------------------------------------


def test_unauthenticated_upload_and_job_status_are_rejected(client):
    get_upload = client.get("/upload")
    assert get_upload.status_code == 302
    assert "/login" in get_upload.headers["Location"]

    post_html = client.post(
        "/upload",
        data={"video": (io.BytesIO(b"fake"), "clip.mp4")},
        content_type="multipart/form-data",
    )
    assert post_html.status_code == 302
    assert "/login" in post_html.headers["Location"]

    post_json = client.post(
        "/upload",
        data={"video": (io.BytesIO(b"fake"), "clip.mp4")},
        headers={"Accept": "application/json"},
        content_type="multipart/form-data",
    )
    assert post_json.status_code == 401
    assert post_json.get_json() == {"error": "authentication required"}

    job_resp = client.get("/api/jobs/nonexistent")
    assert job_resp.status_code == 401
    assert job_resp.get_json() == {"error": "authentication required"}


def test_viewer_cannot_upload_or_poll_jobs(app):
    app.extensions["traffic"]["system"].db.create_user(
        "viewer_u", hash_password("ViewerPass!123"), "viewer"
    )
    viewer = app.test_client()
    login(viewer, "viewer_u", "ViewerPass!123")
    token = page_csrf(viewer)

    upload_resp = viewer.post(
        "/upload",
        data={"video": (io.BytesIO(b"fake"), "clip.mp4")},
        headers={"X-CSRF-Token": token, "Accept": "application/json"},
        content_type="multipart/form-data",
    )
    assert upload_resp.status_code == 403

    job_resp = viewer.get("/api/jobs/any-id")
    assert job_resp.status_code == 403


def test_upload_requires_valid_csrf_token(admin_client):
    missing = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"fake"), "clip.mp4")},
        content_type="multipart/form-data",
    )
    assert missing.status_code == 403
    assert "csrf" in missing.get_json()["error"].lower()

    invalid = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"fake"), "clip.mp4")},
        headers={"X-CSRF-Token": "invalid-token"},
        content_type="multipart/form-data",
    )
    assert invalid.status_code == 403
    assert "csrf" in invalid.get_json()["error"].lower()


# ---------------------------------------------------------------------------
# Upload payload & filename validation
# ---------------------------------------------------------------------------


def test_upload_rejects_missing_file_and_empty_filename(admin_client):
    token = page_csrf(admin_client)

    missing_field = admin_client.post(
        "/upload",
        data={},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert missing_field.status_code == 400
    assert missing_field.get_json() == {"error": "no video file provided"}

    empty_filename = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"some bytes"), "")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert empty_filename.status_code == 400
    assert empty_filename.get_json() == {"error": "no video file provided"}


@pytest.mark.parametrize(
    "filename",
    [
        "payload.exe",
        "notes.txt",
        "index.html",
        "SCRIPT.EXE",
        "no_extension",
    ],
)
def test_upload_rejects_disallowed_extensions(admin_client, filename):
    token = page_csrf(admin_client)
    resp = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"not a video"), filename)},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "unsupported file type" in resp.get_json()["error"]


def test_upload_rejects_unreadable_video_and_cleans_up_file(admin_client, app):
    token = page_csrf(admin_client)
    uploads_dir = Path(app.extensions["traffic"]["config"]["uploads"]["dir"])

    resp = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"corrupt mp4 payload"), "corrupt.mp4")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "file is not a readable video"}
    assert list(uploads_dir.iterdir()) == []


def test_path_traversal_unreadable_file_is_rejected_and_contained(admin_client, app):
    token = page_csrf(admin_client)
    uploads_dir = Path(app.extensions["traffic"]["config"]["uploads"]["dir"])
    parent_dir = uploads_dir.parent

    resp = admin_client.post(
        "/upload",
        data={"video": (io.BytesIO(b"not a readable video"), "../../evil.mp4")},
        headers={"X-CSRF-Token": token},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "file is not a readable video"}
    assert list(uploads_dir.iterdir()) == []
    assert not (parent_dir / "evil.mp4").exists()
    assert not (parent_dir.parent / "evil.mp4").exists()


def test_path_traversal_valid_video_is_sanitized_to_uploads_dir(
    admin_client, app, tiny_video, monkeypatch
):
    calls: list[tuple[str, str | None]] = []
    _install_fast_processor(app, monkeypatch, calls=calls)
    token = page_csrf(admin_client)

    uploads_dir = Path(app.extensions["traffic"]["config"]["uploads"]["dir"]).resolve()
    output_dir = Path(app.extensions["traffic"]["config"]["uploads"]["output_dir"]).resolve()

    with tiny_video.open("rb") as handle:
        resp = admin_client.post(
            "/upload",
            data={"video": (handle, "../../evil.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]
    job = _poll_job(admin_client, job_id)
    assert job["status"] == "done", job

    # Filename traversal segments must be stripped by secure_filename().
    assert job["name"] == "evil.mp4"
    assert job["result"]["original_name"] == "evil.mp4"

    assert len(calls) == 1
    stored_input = Path(calls[0][0]).resolve()
    stored_output = Path(calls[0][1]).resolve()
    assert stored_input.parent == uploads_dir
    assert stored_output.parent == output_dir
    assert ".." not in stored_input.name
    assert ".." not in stored_output.name
    assert not (uploads_dir.parent / "evil.mp4").exists()
    assert admin_client.get("/output/../../evil.mp4").status_code == 404


# ---------------------------------------------------------------------------
# End-to-end upload, polling, and job status schema
# ---------------------------------------------------------------------------


def test_valid_upload_lifecycle_and_job_status_schema(
    admin_client, app, tiny_video, monkeypatch
):
    started_evt = threading.Event()
    release_evt = threading.Event()
    _install_fast_processor(
        app,
        monkeypatch,
        started_event=started_evt,
        release_event=release_evt,
    )
    token = page_csrf(admin_client)

    with tiny_video.open("rb") as handle:
        resp = admin_client.post(
            "/upload",
            data={"video": (handle, "intersection_clip.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    queued_payload = resp.get_json()
    job_id = queued_payload["job_id"]
    assert queued_payload["status"] == "queued"
    assert isinstance(job_id, str) and len(job_id) == 12
    assert queued_payload["poll"] == f"/api/jobs/{job_id}"

    # Verify intermediate running state while processor is blocked on release_evt.
    assert started_evt.wait(timeout=2.0), "background job never started"
    running_resp = admin_client.get(queued_payload["poll"])
    assert running_resp.status_code == 200
    running_job = running_resp.get_json()
    assert running_job["id"] == job_id
    assert running_job["name"] == "intersection_clip.mp4"
    assert running_job["status"] == "running"
    assert isinstance(running_job["created"], (int, float))
    assert isinstance(running_job["started"], (int, float))
    assert running_job["finished"] is None
    assert running_job["result"] is None
    assert running_job["error"] is None
    assert running_job["meta"] == {"username": "admin"}

    # Allow processor to finish and poll until completion.
    release_evt.set()
    done_job = _poll_job(admin_client, job_id)
    assert done_job["id"] == job_id
    assert done_job["name"] == "intersection_clip.mp4"
    assert done_job["status"] == "done"
    assert done_job["error"] is None
    assert done_job["meta"] == {"username": "admin"}
    assert done_job["created"] <= done_job["started"] <= done_job["finished"]

    result = done_job["result"]
    assert result["frames_total"] == 8
    assert result["frames_processed"] == 4
    assert result["detections_total"] == 3
    assert result["violations_total"] == 1
    assert result["original_name"] == "intersection_clip.mp4"
    assert result["output_url"].startswith("/output/annotated_")
    assert result["output_url"].endswith(".mp4")

    # Annotated output must be served and DB records must be written.
    output_resp = admin_client.get(result["output_url"])
    assert output_resp.status_code == 200
    assert len(output_resp.data) > 0

    db = app.extensions["traffic"]["system"].db
    uploads = db.recent_uploads()
    assert uploads
    assert uploads[0]["original_name"] == "intersection_clip.mp4"
    assert uploads[0]["username"] == "admin"
    assert uploads[0]["frames"] == 8
    assert uploads[0]["detections"] == 3
    assert uploads[0]["violations"] == 1

    audits = db.recent_audit()
    assert any(a["action"] == "upload" and a["detail"] == "intersection_clip.mp4" for a in audits)


def test_unknown_job_id_returns_404(admin_client):
    resp = admin_client.get("/api/jobs/does-not-exist")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "job not found"}


# ---------------------------------------------------------------------------
# Failure propagation and server resilience
# ---------------------------------------------------------------------------


def test_job_failure_propagates_cleanly_without_crashing_server(
    admin_client, app, tiny_video, monkeypatch
):
    _install_fast_processor(
        app,
        monkeypatch,
        error=RuntimeError("simulated decoder crash"),
    )
    token = page_csrf(admin_client)

    with tiny_video.open("rb") as handle:
        resp = admin_client.post(
            "/upload",
            data={"video": (handle, "failing.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    failed_job = _poll_job(admin_client, job_id)
    assert failed_job["id"] == job_id
    assert failed_job["name"] == "failing.mp4"
    assert failed_job["status"] == "error"
    assert "simulated decoder crash" in failed_job["error"]
    assert failed_job["result"] is None
    assert isinstance(failed_job["started"], (int, float))
    assert isinstance(failed_job["finished"], (int, float))
    assert failed_job["created"] <= failed_job["started"] <= failed_job["finished"]

    # Server remains healthy and can still process subsequent uploads cleanly.
    health = admin_client.get("/healthz")
    assert health.status_code == 200
    assert health.get_json()["status"] == "ok"

    _install_fast_processor(app, monkeypatch)
    with tiny_video.open("rb") as handle:
        recovery_resp = admin_client.post(
            "/upload",
            data={"video": (handle, "recovered.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert recovery_resp.status_code == 202
    recovered_job = _poll_job(admin_client, recovery_resp.get_json()["job_id"])
    assert recovered_job["status"] == "done"
    assert recovered_job["result"]["original_name"] == "recovered.mp4"
