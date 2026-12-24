from __future__ import annotations

import time
from pathlib import Path

from core.security import (
    RateLimiter,
    UserStore,
    generate_csrf,
    hash_password,
    role_allows,
    validate_csrf,
    verify_password,
)
from tests.conftest import login, page_csrf


def test_password_hash_roundtrip():
    digest = hash_password("correct horse battery staple")
    assert digest != "correct horse battery staple"
    assert verify_password(digest, "correct horse battery staple")
    assert not verify_password(digest, "wrong password")
    assert not verify_password("garbage", "anything")


def test_role_hierarchy():
    assert role_allows("admin", "viewer")
    assert role_allows("admin", "operator")
    assert role_allows("operator", "viewer")
    assert not role_allows("viewer", "operator")
    assert not role_allows(None, "viewer")
    assert role_allows("viewer", None)


def test_rate_limiter_window():
    limiter = RateLimiter()
    for _ in range(3):
        assert limiter.allow("ip", limit=3, window_seconds=60)
    assert not limiter.allow("ip", limit=3, window_seconds=60)
    limiter.reset("ip")
    assert limiter.allow("ip", limit=3, window_seconds=60)


def test_csrf_token_roundtrip(app):
    with app.test_request_context("/"):
        token = generate_csrf()
        assert validate_csrf(token)
        assert not validate_csrf("tampered")
        assert not validate_csrf(None)


def test_user_store_authenticates_and_respects_active_flag(system):
    store = UserStore(system.db, bootstrap_user="root", bootstrap_password="ChangeMe!123")
    assert store.authenticate("root", "ChangeMe!123") == {"username": "root", "role": "admin"}
    assert store.authenticate("root", "wrong") is None

    system.db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    assert store.authenticate("viewer1", "ViewerPass!123")["role"] == "viewer"
    assert system.db.set_user_active("viewer1", False)
    assert store.authenticate("viewer1", "ViewerPass!123") is None
    assert store.change_password("viewer1", "AnotherPass!123")
    system.db.set_user_active("viewer1", True)
    assert store.authenticate("viewer1", "AnotherPass!123") is not None


def _upload_and_wait(client, video_path: Path) -> tuple[str, dict]:
    token = page_csrf(client)
    with video_path.open("rb") as handle:
        response = client.post(
            "/upload",
            data={"video": (handle, "clip.mp4")},
            headers={"X-CSRF-Token": token},
            content_type="multipart/form-data",
        )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.json["job_id"]
    job = {}
    for _ in range(60):
        time.sleep(0.1)
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        job = res.json
        if job["status"] in ("done", "error"):
            break
    assert job["status"] == "done", job
    return job_id, job


def test_upload_job_and_output_enforce_ownership_and_redact_path(app, tiny_video):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op1", hash_password("Operator1!123"), "operator")
    db.create_user("op2", hash_password("Operator2!123"), "operator")

    op1 = login(app.test_client(), "op1", "Operator1!123")
    op2 = login(app.test_client(), "op2", "Operator2!123")
    admin = login(app.test_client(), "admin", "ChangeMe!123")

    job_id, job = _upload_and_wait(op1, tiny_video)
    result = job["result"]
    assert "output_path" not in result
    output_url = result["output_url"]
    assert output_url.startswith("/output/")
    assert output_url.endswith(".mp4")

    # Owner can read job and download output as an MP4 attachment.
    r_op1_job = op1.get(f"/api/jobs/{job_id}")
    assert r_op1_job.status_code == 200
    assert "output_path" not in r_op1_job.json["result"]
    r_op1_out = op1.get(output_url)
    assert r_op1_out.status_code == 200
    assert r_op1_out.mimetype == "video/mp4"
    assert "attachment" in r_op1_out.headers.get("Content-Disposition", "")

    # Admin can read any operator's job and output.
    r_admin_job = admin.get(f"/api/jobs/{job_id}")
    assert r_admin_job.status_code == 200
    assert "output_path" not in r_admin_job.json["result"]
    r_admin_out = admin.get(output_url)
    assert r_admin_out.status_code == 200

    # Second operator is blocked from another operator's job and output.
    r_op2_job = op2.get(f"/api/jobs/{job_id}")
    r_op2_out = op2.get(output_url)
    assert r_op2_job.status_code in (403, 404)
    assert r_op2_out.status_code in (403, 404)

    # Output ownership persists via SQLite even after the in-memory job is pruned.
    app.extensions["traffic"]["jobs"]._jobs.clear()
    assert op1.get(output_url).status_code == 200
    assert admin.get(output_url).status_code == 200
    assert op2.get(output_url).status_code in (403, 404)


def test_output_endpoint_blocks_non_mp4_unregistered_and_symlinks(app, tiny_video):
    db = app.extensions["traffic"]["system"].db
    db.create_user("op1", hash_password("Operator1!123"), "operator")
    op1 = login(app.test_client(), "op1", "Operator1!123")
    admin = login(app.test_client(), "admin", "ChangeMe!123")

    output_dir = Path(app.extensions["traffic"]["config"]["uploads"]["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # Non-MP4 files such as system_stats_*.json must be rejected with 404.
    canary = output_dir / "system_stats_canary.json"
    canary.write_text('{"secret": true}', encoding="utf-8")
    assert op1.get("/output/system_stats_canary.json").status_code == 404
    assert admin.get("/output/system_stats_canary.json").status_code == 404

    # Unregistered MP4 files in output/ must be rejected with 404.
    unregistered = output_dir / "unregistered.mp4"
    unregistered.write_bytes(tiny_video.read_bytes())
    assert op1.get("/output/unregistered.mp4").status_code == 404
    assert admin.get("/output/unregistered.mp4").status_code == 404

    # Subdirectory MP4 files must be rejected with 404 even if registered.
    subdir = output_dir / "nested"
    subdir.mkdir(exist_ok=True)
    nested_mp4 = subdir / "nested.mp4"
    nested_mp4.write_bytes(tiny_video.read_bytes())
    assert op1.get("/output/nested/nested.mp4").status_code == 404

    # Symlinks inside output/ must be rejected with 404 even if pointing to a registered MP4.
    _, job = _upload_and_wait(op1, tiny_video)
    registered_name = Path(job["result"]["output_url"]).name
    symlink = output_dir / "alias.mp4"
    symlink.symlink_to(output_dir / registered_name)
    assert op1.get("/output/alias.mp4").status_code == 404
    assert admin.get("/output/alias.mp4").status_code == 404
