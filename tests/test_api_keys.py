from __future__ import annotations

import hashlib
import hmac
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask

from core.api_keys import APIKeyStore, KEY_PREFIX
from dashboard.api_keys_routes import api_keys_bp, register_api_keys_routes


@pytest.fixture
def store(tmp_path):
    s = APIKeyStore(tmp_path / "api_keys.db")
    yield s
    s.close()


@pytest.fixture
def keys_app(tmp_path):
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret-key",
        API_KEY="admin-machine-key",
    )
    key_store = APIKeyStore(tmp_path / "routes_keys.db")
    register_api_keys_routes(app, store=key_store)
    yield app
    key_store.close()


@pytest.fixture
def keys_client(keys_app):
    return keys_app.test_client()


def test_create_key_format_and_uniqueness(store):
    first = store.create_key("ci-metrics", ["metrics:read"], created_by="admin")
    second = store.create_key("ci-metrics-2", ["metrics:read"], created_by="admin")

    assert first["api_key"].startswith(KEY_PREFIX)
    assert len(first["api_key"]) > len(KEY_PREFIX) + 32
    assert first["key_prefix"] == first["api_key"][:12]
    assert first["id"] != second["id"]
    assert first["api_key"] != second["api_key"]
    assert first["scopes"] == ["metrics:read"]
    assert first["created_by"] == "admin"
    assert first["revoked_at"] is None
    assert first["last_used_at"] is None
    assert "key_hash" not in first


def test_key_stored_only_as_sha256_hash(store):
    created = store.create_key("ingest-bot", ["signals:read", "violations:read"])
    raw_key = created["api_key"]
    expected_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    conn = sqlite3.connect(store.db_path)
    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal_mode.lower() == "wal"

        row = conn.execute(
            "SELECT id, name, key_prefix, key_hash, scopes_json FROM api_keys WHERE id = ?",
            (created["id"],),
        ).fetchone()
        assert row is not None
        assert row[3] == expected_hash
        # Raw key must not appear in any column
        for value in row:
            assert raw_key not in str(value)
    finally:
        conn.close()


def test_verify_key_updates_last_used_and_checks_scopes(store):
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)

    created = store.create_key("telemetry", ["metrics:read", "signals:read"], now=t0)
    raw_key = created["api_key"]

    # Missing scope rejected without updating last_used_at
    assert store.verify_key(raw_key, required_scope="admin:write", now=t1) is None
    assert store.get_key(created["id"])["last_used_at"] is None

    # Valid scope accepted and updates last_used_at
    verified = store.verify_key(raw_key, required_scope="metrics:read", now=t1)
    assert verified is not None
    assert verified["id"] == created["id"]
    assert verified["last_used_at"] == t1.isoformat()
    assert "api_key" not in verified
    assert "key_hash" not in verified

    # Verify without required_scope also succeeds and advances last_used_at
    verified2 = store.verify_key(raw_key, now=t2)
    assert verified2 is not None
    assert verified2["last_used_at"] == t2.isoformat()


def test_verify_key_wildcard_scope(store):
    created = store.create_key("superuser-bot", ["*"])
    verified = store.verify_key(created["api_key"], required_scope="signals:override")
    assert verified is not None
    assert verified["id"] == created["id"]


def test_verify_key_expiry(store):
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    created = store.create_key("short-lived", ["metrics:read"], ttl_seconds=60, now=t0)
    raw_key = created["api_key"]

    assert created["expires_at"] == (t0 + timedelta(seconds=60)).isoformat()

    # Valid before expiry
    assert store.verify_key(raw_key, now=t0 + timedelta(seconds=59)) is not None
    # Rejected at exact expiry timestamp and after
    assert store.verify_key(raw_key, now=t0 + timedelta(seconds=60)) is None
    assert store.verify_key(raw_key, now=t0 + timedelta(seconds=120)) is None


def test_revoke_key_and_list_filtering(store):
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=1)

    active = store.create_key("active-key", ["metrics:read"], now=t0)
    to_revoke = store.create_key("revoked-key", ["metrics:read"], now=t0)

    assert store.revoke_key(to_revoke["id"], now=t1) is True
    # Revoking again returns False
    assert store.revoke_key(to_revoke["id"], now=t1) is False
    # Revoking non-existent key returns False
    assert store.revoke_key("nonexistent-id") is False

    # Revoked key cannot be verified
    assert store.verify_key(to_revoke["api_key"], now=t1) is None
    assert store.verify_key(active["api_key"], now=t1) is not None

    # list_keys excludes revoked by default and never exposes hashes or raw keys
    listed_active = store.list_keys()
    assert [item["id"] for item in listed_active] == [active["id"]]
    for item in listed_active:
        assert "key_hash" not in item
        assert "api_key" not in item

    listed_all = store.list_keys(include_revoked=True)
    assert {item["id"] for item in listed_all} == {active["id"], to_revoke["id"]}
    revoked_meta = next(item for item in listed_all if item["id"] == to_revoke["id"])
    assert revoked_meta["revoked_at"] == t1.isoformat()


def test_constant_time_invalid_key_rejection(store, monkeypatch):
    created = store.create_key("real-key", ["metrics:read"])
    raw_key = created["api_key"]

    compare_calls: list[tuple[str, str]] = []
    real_compare = hmac.compare_digest

    def spy_compare(a, b):
        compare_calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr("core.api_keys.hmac.compare_digest", spy_compare)

    # Same prefix, mutated suffix -> hits DB row and compares digests
    mutated = raw_key[:-1] + ("A" if raw_key[-1] != "A" else "B")
    assert store.verify_key(mutated) is None
    assert len(compare_calls) >= 1

    # Unknown prefix and empty / malformed keys -> rejected via constant-time compare
    compare_calls.clear()
    assert store.verify_key("stm_completely_unknown_key_value_1234567890") is None
    assert len(compare_calls) >= 1

    compare_calls.clear()
    assert store.verify_key("") is None
    assert store.verify_key("wrong_prefix_key") is None
    assert len(compare_calls) >= 2


def test_create_key_input_validation(store):
    with pytest.raises(ValueError):
        store.create_key("", ["metrics:read"])
    with pytest.raises(ValueError):
        store.create_key("   ", ["metrics:read"])
    with pytest.raises(ValueError):
        store.create_key("bad-scopes", "metrics:read")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.create_key("empty-scope-item", [""])
    with pytest.raises(ValueError):
        store.create_key("bad-ttl", ["metrics:read"], ttl_seconds=0)
    with pytest.raises(ValueError):
        store.create_key("neg-ttl", ["metrics:read"], ttl_seconds=-5)
    with pytest.raises(ValueError):
        store.create_key("bool-ttl", ["metrics:read"], ttl_seconds=True)


def test_store_thread_safety(store):
    errors: list[Exception] = []
    created_keys: list[dict] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            k = store.create_key(f"worker-{idx}", ["metrics:read"])
            with lock:
                created_keys.append(k)
            verified = store.verify_key(k["api_key"], required_scope="metrics:read")
            assert verified is not None
            assert verified["id"] == k["id"]
            _ = store.list_keys()
        except Exception as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(created_keys) == 12
    assert len(store.list_keys()) == 12


def test_routes_unauthenticated_rejected_with_no_store(keys_client):
    get_resp = keys_client.get("/api/v1/api-keys")
    assert get_resp.status_code == 401
    assert get_resp.headers.get("Cache-Control") == "no-store"

    post_resp = keys_client.post("/api/v1/api-keys", json={"name": "unauth", "scopes": ["metrics:read"]})
    assert post_resp.status_code == 401
    assert post_resp.headers.get("Cache-Control") == "no-store"

    del_resp = keys_client.delete("/api/v1/api-keys/some-id")
    assert del_resp.status_code == 401
    assert del_resp.headers.get("Cache-Control") == "no-store"

    bad_key_resp = keys_client.get("/api/v1/api-keys", headers={"X-API-Key": "wrong-key"})
    assert bad_key_resp.status_code == 401
    assert bad_key_resp.headers.get("Cache-Control") == "no-store"


def test_routes_crud_lifecycle_and_no_store(keys_client):
    headers = {"X-API-Key": "admin-machine-key"}

    # Initially empty
    initial = keys_client.get("/api/v1/api-keys", headers=headers)
    assert initial.status_code == 200
    assert initial.headers.get("Cache-Control") == "no-store"
    assert initial.json == {"keys": [], "count": 0}

    # Create key -> 201 with one-time api_key + metadata
    created = keys_client.post(
        "/api/v1/api-keys",
        json={"name": "grafana-poller", "scopes": ["metrics:read", "stats:read"], "ttl_seconds": 3600},
        headers=headers,
    )
    assert created.status_code == 201
    assert created.headers.get("Cache-Control") == "no-store"
    body = created.json
    assert body["name"] == "grafana-poller"
    assert body["scopes"] == ["metrics:read", "stats:read"]
    assert body["created_by"] == "api-client"
    assert body["api_key"].startswith(KEY_PREFIX)
    assert body["expires_at"] is not None
    assert "key_hash" not in body
    key_id = body["id"]

    # List returns metadata only (no api_key, no key_hash)
    listed = keys_client.get("/api/v1/api-keys", headers=headers)
    assert listed.status_code == 200
    assert listed.headers.get("Cache-Control") == "no-store"
    assert listed.json["count"] == 1
    item = listed.json["keys"][0]
    assert item["id"] == key_id
    assert item["name"] == "grafana-poller"
    assert "api_key" not in item
    assert "key_hash" not in item

    # Revoke key -> 200
    deleted = keys_client.delete(f"/api/v1/api-keys/{key_id}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.headers.get("Cache-Control") == "no-store"
    assert deleted.json == {"id": key_id, "revoked": True}

    # Revoking again -> 404
    deleted_again = keys_client.delete(f"/api/v1/api-keys/{key_id}", headers=headers)
    assert deleted_again.status_code == 404
    assert deleted_again.headers.get("Cache-Control") == "no-store"

    # Default list now empty; include_revoked=true returns it
    after_revoke = keys_client.get("/api/v1/api-keys", headers=headers)
    assert after_revoke.status_code == 200
    assert after_revoke.json["count"] == 0

    with_revoked = keys_client.get("/api/v1/api-keys?include_revoked=true", headers=headers)
    assert with_revoked.status_code == 200
    assert with_revoked.json["count"] == 1
    assert with_revoked.json["keys"][0]["revoked_at"] is not None


def test_routes_validation_errors(keys_client):
    headers = {"X-API-Key": "admin-machine-key"}

    bad_body = keys_client.post("/api/v1/api-keys", data="not-json", headers=headers)
    assert bad_body.status_code == 400
    assert bad_body.headers.get("Cache-Control") == "no-store"

    bad_scopes = keys_client.post(
        "/api/v1/api-keys",
        json={"name": "bad", "scopes": "metrics:read"},
        headers=headers,
    )
    assert bad_scopes.status_code == 400
    assert bad_scopes.headers.get("Cache-Control") == "no-store"

    missing_name = keys_client.post(
        "/api/v1/api-keys",
        json={"scopes": ["metrics:read"]},
        headers=headers,
    )
    assert missing_name.status_code == 400
    assert missing_name.headers.get("Cache-Control") == "no-store"


def test_register_api_keys_routes_idempotent(tmp_path):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="s", API_KEYS_DB_PATH=str(tmp_path / "idemp.db"))
    store1 = register_api_keys_routes(app)
    store2 = register_api_keys_routes(app, store=store1)
    assert store1 is store2
    assert api_keys_bp.name in app.blueprints
    store1.close()
