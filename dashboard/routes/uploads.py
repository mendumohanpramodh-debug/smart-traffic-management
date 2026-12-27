"""Video upload, background job status, and annotated output routes."""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from flask import abort, current_app, jsonify, render_template, request, send_file, url_for
from werkzeug.utils import secure_filename

from core.config import project_path
from core.security import client_ip, current_user, login_required, validate_csrf
from dashboard.jobs import JobQueueFullError
from dashboard.routes._blueprint import UnprefixedBlueprint

ALLOWED_VIDEO = {".mp4", ".avi", ".mov", ".mkv", ".webm"}

bp = UnprefixedBlueprint("uploads", __name__)


def _ext(filename: str) -> str:
    return Path(filename).suffix.lower()


def _cleanup_output_dir(
    output_dir: Path,
    uploads_cfg: dict,
    *,
    max_age_seconds: float | None = None,
    keep: set[Path] | None = None,
) -> int:
    """Enforce TTL, max file count, and max directory size on annotated outputs."""
    if not output_dir.exists():
        return 0
    keep_resolved = {p.resolve() for p in (keep or set())}
    now = time.time()
    if max_age_seconds is None:
        retention_hours = float(uploads_cfg.get("output_retention_hours", 24) or 0)
        ttl_seconds = retention_hours * 3600.0 if retention_hours > 0 else 0.0
    else:
        ttl_seconds = max(0.0, float(max_age_seconds))

    max_files = int(uploads_cfg.get("max_output_files", 50) or 0)
    max_bytes = int(float(uploads_cfg.get("max_output_mb", 500) or 0) * 1024 * 1024)

    entries: list[tuple[Path, float, int]] = []
    for entry in output_dir.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        entries.append((entry, st.st_mtime, st.st_size))

    removed = 0
    remaining: list[tuple[Path, float, int]] = []
    for path, mtime, size in entries:
        resolved = path.resolve()
        if ttl_seconds > 0 and resolved not in keep_resolved and (now - mtime) > ttl_seconds:
            try:
                path.unlink(missing_ok=True)
                removed += 1
                continue
            except OSError:
                pass
        remaining.append((path, mtime, size))

    # Oldest files first for count and size caps.
    remaining.sort(key=lambda item: item[1])

    if max_files > 0 and len(remaining) > max_files:
        kept: list[tuple[Path, float, int]] = []
        excess = len(remaining) - max_files
        for path, mtime, size in remaining:
            if excess > 0 and path.resolve() not in keep_resolved:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                    excess -= 1
                    continue
                except OSError:
                    pass
            kept.append((path, mtime, size))
        remaining = kept

    if max_bytes > 0:
        total_bytes = sum(size for _, _, size in remaining)
        if total_bytes > max_bytes:
            for path, _, size in remaining:
                if total_bytes <= max_bytes:
                    break
                if path.resolve() in keep_resolved:
                    continue
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                    total_bytes -= size
                except OSError:
                    pass

    return removed


def _cleanup_stale_files(directory: Path, max_age_seconds: float) -> int:
    """Remove regular non-hidden files older than max_age_seconds."""
    if not directory.exists() or max_age_seconds <= 0:
        return 0
    now = time.time()
    removed = 0
    for entry in directory.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            if (now - entry.stat().st_mtime) > max_age_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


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
    if jobs.is_full():
        return jsonify({"error": "upload processing queue is full; try again later"}), 503

    uploads_cfg = config.get("uploads", {})
    uploads_dir = project_path(uploads_cfg.get("dir", "uploads"))
    output_dir = project_path(uploads_cfg.get("output_dir", "output"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    safe = secure_filename(file.filename) or "video.mp4"
    stored = f"{uuid.uuid4().hex[:10]}_{safe}"
    input_path = uploads_dir / stored
    output_path = output_dir / f"annotated_{stored.rsplit('.', 1)[0]}.mp4"
    file.save(str(input_path))

    # Reject files that are not readable videos or exceed configured bounds.
    import cv2

    probe = cv2.VideoCapture(str(input_path))
    if not probe.isOpened():
        probe.release()
        input_path.unlink(missing_ok=True)
        return jsonify({"error": "file is not a readable video"}), 400
    frame_count = int(probe.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = float(probe.get(cv2.CAP_PROP_FPS) or 0.0)
    probe.release()

    max_frames = int(uploads_cfg.get("max_frames") or 0)
    max_duration = float(uploads_cfg.get("max_duration_seconds") or 0)
    if max_frames > 0 and frame_count > max_frames:
        input_path.unlink(missing_ok=True)
        return jsonify({"error": f"video exceeds maximum allowed frame count ({max_frames})"}), 400
    if max_duration > 0 and frame_count > 0 and fps > 0 and (frame_count / fps) > max_duration:
        input_path.unlink(missing_ok=True)
        return jsonify({"error": f"video exceeds maximum allowed duration ({max_duration:g}s)"}), 400

    username = current_user()["username"]
    system.db.audit(username, current_user()["role"], "upload", safe, ip)
    app = current_app._get_current_object()

    job_id = uuid.uuid4().hex[:12]

    def on_progress(frames_done: int, frames_total: int | None, frames_processed: int) -> None:
        jobs.update_progress(job_id, frames_done, frames_total, frames_processed)

    def run():
        try:
            with app.app_context():
                result = system.process_video_file(
                    str(input_path),
                    str(output_path),
                    max_frames=max_frames or None,
                    progress_callback=on_progress,
                )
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
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        finally:
            input_path.unlink(missing_ok=True)
            _cleanup_output_dir(output_dir, uploads_cfg, keep={output_path.resolve()})

    try:
        jobs.submit(
            safe,
            run,
            meta={"username": username, "filename": stored, "output_name": output_path.name},
            job_id=job_id,
        )
    except JobQueueFullError:
        input_path.unlink(missing_ok=True)
        return jsonify({"error": "upload processing queue is full; try again later"}), 503
    return jsonify({"status": "queued", "job_id": job_id, "poll": url_for("api_job", job_id=job_id)}), 202


def _existing_output_url(output_dir_resolved: Path, raw_path: str | None) -> tuple[str | None, str | None]:
    if not raw_path:
        return None, None
    output_name = Path(str(raw_path)).name
    if not output_name:
        return None, None
    candidate = (output_dir_resolved / output_name).resolve()
    if output_dir_resolved in candidate.parents and candidate.is_file():
        return output_name, "/output/" + quote(output_name)
    return output_name, None


@bp.route("/api/jobs")
@login_required("operator")
def api_jobs():
    ext = current_app.extensions["traffic"]
    config = ext["config"]
    system = ext["system"]
    jobs = ext["jobs"]

    raw_limit = request.args.get("limit")
    if raw_limit is None or raw_limit == "":
        limit = 20
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be an integer"}), 400
        limit = max(1, min(limit, 100))

    output_dir_resolved = project_path(config.get("uploads", {}).get("output_dir", "output")).resolve()
    merged: list[dict] = []
    seen_outputs: set[str] = set()

    for job in jobs.list():
        created = job.get("created") or 0
        job["created_at"] = datetime.fromtimestamp(created, tz=timezone.utc).isoformat(timespec="seconds")
        result = job.get("result")
        raw_output = None
        if isinstance(result, dict):
            raw_output = result.get("output_path") or result.get("output_url")
        if not raw_output:
            raw_output = (job.get("meta") or {}).get("output_name")
        output_name, output_url = _existing_output_url(output_dir_resolved, raw_output)
        if output_name:
            seen_outputs.add(output_name)
        if isinstance(result, dict):
            result["output_url"] = output_url
        merged.append(job)

    for row in system.db.recent_uploads(limit=limit):
        output_name, output_url = _existing_output_url(output_dir_resolved, row.get("output_path"))
        if output_name and output_name in seen_outputs:
            continue
        if output_name:
            seen_outputs.add(output_name)
        ts = row.get("ts")
        created_ts = 0.0
        if ts:
            try:
                created_ts = datetime.fromisoformat(ts).timestamp()
            except ValueError:
                created_ts = 0.0
        display_name = row.get("original_name") or row.get("filename") or "video"
        frames = row.get("frames")
        merged.append(
            {
                "id": f"upload-{row['id']}",
                "name": display_name,
                "status": "done",
                "created": created_ts,
                "created_at": ts,
                "started": None,
                "finished": created_ts,
                "progress": {
                    "frames_done": frames or 0,
                    "frames_total": frames,
                    "frames_processed": None,
                    "percent": 100,
                },
                "result": {
                    "frames_total": frames or 0,
                    "frames_processed": None,
                    "detections_total": row.get("detections") or 0,
                    "violations_total": row.get("violations") or 0,
                    "output_url": output_url,
                    "original_name": display_name,
                },
                "error": None,
                "meta": {"username": row.get("username"), "persisted": True},
            }
        )

    merged.sort(key=lambda item: item.get("created") or 0, reverse=True)
    return jsonify({"jobs": merged[:limit]})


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
