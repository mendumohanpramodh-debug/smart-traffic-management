"""Video upload, background job status, and annotated output routes."""

from __future__ import annotations

import uuid
from pathlib import Path
from urllib.parse import quote

from flask import abort, current_app, jsonify, render_template, request, send_file, url_for
from werkzeug.utils import secure_filename

from core.config import project_path
from core.security import client_ip, current_user, login_required, validate_csrf
from dashboard.routes._blueprint import UnprefixedBlueprint

ALLOWED_VIDEO = {".mp4", ".avi", ".mov", ".mkv", ".webm"}

bp = UnprefixedBlueprint("uploads", __name__)


def _ext(filename: str) -> str:
    return Path(filename).suffix.lower()


@bp.route("/upload", methods=["GET", "POST"])
@login_required("operator")
def upload():
    ext = current_app.extensions["traffic"]
    config = ext["config"]
    system = ext["system"]
    jobs = ext["jobs"]
    limiter = ext["limiter"]

    if request.method == "GET":
        return render_template("upload.html", max_mb=config.get("uploads", {}).get("max_mb", 200))
    if not validate_csrf(request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")):
        return jsonify({"error": "invalid or missing CSRF token"}), 403
    ip = client_ip()
    if not limiter.allow(f"upload:{ip}", 10, 3600):
        return jsonify({"error": "upload rate limit exceeded"}), 429
    file = request.files.get("video")
    if not file or not file.filename:
        return jsonify({"error": "no video file provided"}), 400
    if _ext(file.filename) not in ALLOWED_VIDEO:
        return jsonify({"error": f"unsupported file type; allowed: {', '.join(sorted(ALLOWED_VIDEO))}"}), 400

    uploads_dir = project_path(config.get("uploads", {}).get("dir", "uploads"))
    output_dir = project_path(config.get("uploads", {}).get("output_dir", "output"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    safe = secure_filename(file.filename) or "video.mp4"
    stored = f"{uuid.uuid4().hex[:10]}_{safe}"
    input_path = uploads_dir / stored
    output_path = output_dir / f"annotated_{stored.rsplit('.', 1)[0]}.mp4"
    file.save(str(input_path))

    # Reject files that are not readable videos, regardless of extension.
    import cv2

    probe = cv2.VideoCapture(str(input_path))
    if not probe.isOpened():
        probe.release()
        input_path.unlink(missing_ok=True)
        return jsonify({"error": "file is not a readable video"}), 400
    probe.release()

    username = current_user()["username"]
    system.db.audit(username, current_user()["role"], "upload", safe, ip)
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            result = system.process_video_file(str(input_path), str(output_path))
            result["output_url"] = "/output/" + quote(output_path.name)
            result["original_name"] = safe
            system.db.log_upload(
                filename=stored,
                original_name=safe,
                frames=result.get("frames_total"),
                detections=result.get("detections_total"),
                violations=result.get("violations_total"),
                output_path=str(output_path),
                username=username,
            )
            return result

    job_id = jobs.submit(safe, run, meta={"username": username})
    return jsonify({"status": "queued", "job_id": job_id, "poll": url_for("api_job", job_id=job_id)}), 202


@bp.route("/api/jobs/<job_id>")
@login_required("operator")
def api_job(job_id: str):
    jobs = current_app.extensions["traffic"]["jobs"]
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "job not found"}), 404
    return jsonify(job)


@bp.route("/output/<path:name>")
@login_required("operator")
def output_file(name: str):
    config = current_app.extensions["traffic"]["config"]
    output_dir = project_path(config.get("uploads", {}).get("output_dir", "output"))
    target = (output_dir / name).resolve()
    if output_dir.resolve() not in target.parents or not target.exists():
        abort(404)
    return send_file(target, as_attachment=False)
