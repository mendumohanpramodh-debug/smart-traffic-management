"""Live dashboard, MJPEG video stream, and snapshot routes."""

from __future__ import annotations

import threading

from flask import Response, abort, current_app, render_template

from core.config import redact
from core.security import login_required
from dashboard.routes._blueprint import UnprefixedBlueprint

bp = UnprefixedBlueprint("stream", __name__)


@bp.route("/")
@login_required("viewer")
def index():
    ext = current_app.extensions["traffic"]
    config = ext["config"]
    system = ext["system"]
    worker = ext["worker"]
    return render_template(
        "index.html",
        config=redact(config),
        lanes=list(system.signal_controller.lanes),
        worker=worker.status(),
    )


def _stream(system, release_slot):
    boundary = "frame"
    last_seq = 0
    try:
        while True:
            seq, jpeg = system.wait_for_frame(last_seq, timeout=1.0)
            if seq != last_seq:
                last_seq = seq
                if jpeg:
                    yield (
                        b"--"
                        + boundary.encode()
                        + b"\r\nContent-Type: image/jpeg\r\n\r\n"
                        + jpeg
                        + b"\r\n"
                    )
    finally:
        release_slot()


@bp.route("/stream")
@login_required("viewer")
def stream():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    stream_semaphore = ext["stream_semaphore"]

    if not stream_semaphore.acquire(blocking=False):
        return Response(
            "Too many active streams\n",
            status=503,
            mimetype="text/plain",
            headers={"Retry-After": "5"},
        )
    released = False
    release_lock = threading.Lock()

    def _release_slot() -> None:
        nonlocal released
        with release_lock:
            if not released:
                released = True
                stream_semaphore.release()

    try:
        response = Response(
            _stream(system, _release_slot),
            mimetype="multipart/x-mixed-replace; boundary=frame",
        )
        response.call_on_close(_release_slot)
        return response
    except Exception:
        _release_slot()
        raise


@bp.route("/snapshot.jpg")
@login_required("viewer")
def snapshot():
    system = current_app.extensions["traffic"]["system"]
    jpeg = system.latest_frame_jpeg
    if not jpeg:
        abort(404)
    return Response(jpeg, mimetype="image/jpeg")
