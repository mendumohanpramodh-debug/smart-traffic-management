from __future__ import annotations

import json
from datetime import timedelta

import pytest
from flask import Flask

from core.db import Database, _hash_session_id
from core.security import hash_password
from dashboard.sessions_routes import SESSION_REF_LENGTH, register_sessions_routes


@pytest.fixture()
def session_env(tmp_path):
    db = Database(tmp_path / "sessions.db")
    db.create_user("admin", hash_password("AdminPass!123"), "admin")
    db.create_user("alice", hash_password("AlicePass!123"), "operator")
    db.create_user("bob", hash_password("BobPass!12345"), "viewer")

    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret-key-for-sessions-routes",
        API_KEY="test-machine-api-key",
    )
    register_sessions_routes(app, db=db)

    try:
        yield app, db
    finally:
        db.close()


def _client_with_session(app: Flask, raw_sid: str):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["sid"] = raw_sid
    return client


def test_unauthenticated_requests_return_401_with_no_store(session_env):
    app, _db = session_env
    client = app.test_client()

    for method, path in (
        ("GET", "/api/v1/sessions"),
        ("DELETE", "/api/v1/sessions/deadbeef12345678"),
        ("POST", "/api/v1/sessions/revoke-others"),
    ):
        resp = client.open(path, method=method)
        assert resp.status_code == 401
        assert resp.json["error"] == "authentication required"
        assert resp.headers.get("Cache-Control") == "no-store"


def test_list_sessions_redacts_tokens_and_marks_current(session_env):
    app, db = session_env
    sid_current = db.create_session("alice")
    sid_other = db.create_session("alice")
    sid_expired = db.create_session("alice", ttl=timedelta(seconds=-60))
    sid_revoked = db.create_session("alice")
    db.revoke_session(sid_revoked)
    sid_bob = db.create_session("bob")

    client = _client_with_session(app, sid_current)
    resp = client.get("/api/v1/sessions")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"

    raw_body = resp.get_data(as_text=True)
    for raw_token in (sid_current, sid_other, sid_expired, sid_revoked, sid_bob):
        assert raw_token not in raw_body
        assert _hash_session_id(raw_token) not in raw_body

    payload = resp.json
    assert payload["count"] == 2
    sessions = payload["sessions"]
    assert len(sessions) == 2

    by_ref = {item["session_id"]: item for item in sessions}
    current_ref = _hash_session_id(sid_current)[:SESSION_REF_LENGTH]
    other_ref = _hash_session_id(sid_other)[:SESSION_REF_LENGTH]
    assert set(by_ref.keys()) == {current_ref, other_ref}

    assert by_ref[current_ref]["is_current"] is True
    assert by_ref[other_ref]["is_current"] is False
    for item in sessions:
        assert item["username"] == "alice"
        assert item["created_at"]
        assert item["expires_at"]
        assert len(item["session_id"]) == SESSION_REF_LENGTH


def test_delete_single_session_and_not_found_cases(session_env):
    app, db = session_env
    sid_current = db.create_session("alice")
    sid_target = db.create_session("alice")
    sid_bob = db.create_session("bob")

    alice_client = _client_with_session(app, sid_current)
    bob_client = _client_with_session(app, sid_bob)

    target_ref = _hash_session_id(sid_target)[:SESSION_REF_LENGTH]
    bob_ref = _hash_session_id(sid_bob)[:SESSION_REF_LENGTH]

    # Non-admin cannot revoke another user's session.
    denied = alice_client.delete(f"/api/v1/sessions/{bob_ref}")
    assert denied.status_code == 404
    assert denied.headers.get("Cache-Control") == "no-store"
    assert db.get_active_session(sid_bob) is not None

    # Invalid / unknown refs return 404.
    assert alice_client.delete("/api/v1/sessions/not-a-hex-ref").status_code == 404
    assert alice_client.delete("/api/v1/sessions/0000000000000000").status_code == 404

    # Revoking own other session succeeds.
    deleted = alice_client.delete(f"/api/v1/sessions/{target_ref}")
    assert deleted.status_code == 200
    assert deleted.headers.get("Cache-Control") == "no-store"
    assert deleted.json == {"revoked": True, "session_id": target_ref, "username": "alice"}
    assert sid_target not in json.dumps(deleted.json)

    # Target session is now inactive and cannot authenticate.
    assert db.get_active_session(sid_target) is None
    assert _client_with_session(app, sid_target).get("/api/v1/sessions").status_code == 401

    # Repeating delete on already-revoked session returns 404.
    assert alice_client.delete(f"/api/v1/sessions/{target_ref}").status_code == 404

    # Current session and bob's session remain valid.
    assert alice_client.get("/api/v1/sessions").json["count"] == 1
    assert bob_client.get("/api/v1/sessions").status_code == 200


def test_revoke_others_preserves_current_and_other_users(session_env):
    app, db = session_env
    sid_current = db.create_session("alice")
    sid_other_1 = db.create_session("alice")
    sid_other_2 = db.create_session("alice")
    db.create_session("alice", ttl=timedelta(seconds=-30))  # expired; should not be counted
    sid_bob = db.create_session("bob")

    alice_client = _client_with_session(app, sid_current)
    resp = alice_client.post("/api/v1/sessions/revoke-others")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.json == {"revoked_count": 2}

    # Current session still works; other alice sessions are revoked.
    assert db.get_active_session(sid_current) is not None
    assert db.get_active_session(sid_other_1) is None
    assert db.get_active_session(sid_other_2) is None
    assert db.get_active_session(sid_bob) is not None

    listing = alice_client.get("/api/v1/sessions")
    assert listing.status_code == 200
    assert listing.json["count"] == 1
    assert listing.json["sessions"][0]["is_current"] is True

    # Calling revoke-others again revokes 0.
    again = alice_client.post("/api/v1/sessions/revoke-others")
    assert again.status_code == 200
    assert again.json == {"revoked_count": 0}


def test_admin_and_api_key_can_inspect_and_revoke_all_sessions(session_env):
    app, db = session_env
    sid_admin = db.create_session("admin")
    sid_alice = db.create_session("alice")
    sid_bob = db.create_session("bob")

    # Admin sees all active sessions with is_current marked only on admin's session.
    admin_client = _client_with_session(app, sid_admin)
    admin_resp = admin_client.get("/api/v1/sessions")
    assert admin_resp.status_code == 200
    assert admin_resp.headers.get("Cache-Control") == "no-store"
    assert admin_resp.json["count"] == 3
    current_flags = {s["username"]: s["is_current"] for s in admin_resp.json["sessions"]}
    assert current_flags == {"admin": True, "alice": False, "bob": False}

    # API key sees all active sessions with is_current=False for all and tokens redacted.
    api_client = app.test_client()
    api_headers = {"X-API-Key": "test-machine-api-key"}
    api_resp = api_client.get("/api/v1/sessions", headers=api_headers)
    assert api_resp.status_code == 200
    assert api_resp.headers.get("Cache-Control") == "no-store"
    assert api_resp.json["count"] == 3
    assert all(s["is_current"] is False for s in api_resp.json["sessions"])
    for raw_token in (sid_admin, sid_alice, sid_bob):
        assert raw_token not in api_resp.get_data(as_text=True)

    # API key can revoke any user's session.
    bob_ref = _hash_session_id(sid_bob)[:SESSION_REF_LENGTH]
    revoked = api_client.delete(f"/api/v1/sessions/{bob_ref}", headers=api_headers)
    assert revoked.status_code == 200
    assert revoked.json["username"] == "bob"
    assert db.get_active_session(sid_bob) is None

    # API key without a session cookie cannot call revoke-others.
    no_cookie = api_client.post("/api/v1/sessions/revoke-others", headers=api_headers)
    assert no_cookie.status_code == 400
    assert no_cookie.headers.get("Cache-Control") == "no-store"

    # Admin can revoke alice's session.
    alice_ref = _hash_session_id(sid_alice)[:SESSION_REF_LENGTH]
    admin_revoke = admin_client.delete(f"/api/v1/sessions/{alice_ref}")
    assert admin_revoke.status_code == 200
    assert db.get_active_session(sid_alice) is None


def test_revoking_current_session_invalidates_caller(session_env):
    app, db = session_env
    sid_current = db.create_session("alice")
    current_ref = _hash_session_id(sid_current)[:SESSION_REF_LENGTH]

    client = _client_with_session(app, sid_current)
    resp = client.delete(f"/api/v1/sessions/{current_ref}")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    assert db.get_active_session(sid_current) is None

    follow_up = client.get("/api/v1/sessions")
    assert follow_up.status_code == 401


def test_username_filter_restricted_to_privileged_and_registration_idempotent(session_env):
    app, db = session_env
    # Calling register_sessions_routes again must be idempotent.
    register_sessions_routes(app, db=db)

    sid_admin = db.create_session("admin")
    sid_alice = db.create_session("alice")
    db.create_session("bob")

    # Admin can filter by username.
    admin_client = _client_with_session(app, sid_admin)
    filtered = admin_client.get("/api/v1/sessions?username=bob")
    assert filtered.status_code == 200
    assert filtered.json["count"] == 1
    assert filtered.json["sessions"][0]["username"] == "bob"

    # Non-admin username query param cannot escape own-user scope.
    alice_client = _client_with_session(app, sid_alice)
    scoped = alice_client.get("/api/v1/sessions?username=bob")
    assert scoped.status_code == 200
    assert scoped.json["count"] == 1
    assert scoped.json["sessions"][0]["username"] == "alice"

