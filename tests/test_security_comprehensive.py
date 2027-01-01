"""Comprehensive unit test suite for ``core/security.py``.

Covers password hashing and verification, role hierarchy, ``UserStore``,
``RateLimiter`` sliding-window mechanics, client IP resolution, CSRF token
lifecycle and constant-time comparison, ``current_user`` session resolution,
request format detection, ``login_required``, ``api_auth``, and ``require_csrf``.
"""

from __future__ import annotations

import hmac
from types import SimpleNamespace

import pytest
from flask import Flask, g, jsonify, session
from itsdangerous import URLSafeTimedSerializer

from core.db import Database
from core.security import (
    ROLE_ORDER,
    RateLimiter,
    UserStore,
    _wants_json,
    api_auth,
    client_ip,
    csrf_serializer,
    current_user,
    generate_csrf,
    hash_password,
    login_required,
    require_csrf,
    role_allows,
    validate_csrf,
    verify_password,
)


# ---------------------------------------------------------------------------
# Lightweight fixtures (isolated from ML models / camera workers)
# ---------------------------------------------------------------------------


@pytest.fixture
def security_db(tmp_path) -> Database:
    return Database(tmp_path / "security_test.db")


@pytest.fixture
def security_app(security_db: Database) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "unit-test-secret-key"
    app.config["API_KEY"] = "unit-test-api-key"
    app.config["TESTING"] = True
    app.extensions["traffic"] = {"system": SimpleNamespace(db=security_db)}

    @app.route("/login")
    def login():
        return "login-page", 200

    @app.route("/html-any")
    @login_required()
    def html_any():
        return jsonify({"user": g.user}), 200

    @app.route("/html-operator")
    @login_required("operator")
    def html_operator():
        return "operator-ok", 200

    @app.route("/api/protected")
    @login_required()
    def api_protected():
        return jsonify({"user": g.user}), 200

    @app.route("/api/operator-only")
    @login_required("operator")
    def api_operator_only():
        return jsonify({"user": g.user}), 200

    @app.route("/api/multi-role")
    @login_required(["admin", "operator"])
    def api_multi_role():
        return jsonify({"user": g.user}), 200

    @app.route("/api/empty-roles")
    @login_required([])
    def api_empty_roles():
        return jsonify({"user": g.user}), 200

    @app.route("/api/unknown-role")
    @login_required("superadmin")
    def api_unknown_role():
        return jsonify({"user": g.user}), 200

    @app.route("/api/machine")
    @api_auth
    def api_machine():
        return jsonify({"user": g.user}), 200

    @app.route("/api/csrf-protected", methods=["POST"])
    @require_csrf
    def api_csrf_protected():
        return jsonify({"ok": True}), 200

    return app


def _create_user_session(db: Database, username: str, role: str = "viewer", ttl: int = 3600) -> str:
    db.create_user(username, "not-checked-by-session", role)
    return db.create_session(username, ttl=ttl)


# ---------------------------------------------------------------------------
# 1. Password hashing and verification
# ---------------------------------------------------------------------------


class TestPasswordHashing:
    def test_hash_format_and_correct_verification(self):
        password = "CorrectHorse!Battery#Staple99"
        digest = hash_password(password)

        assert digest != password
        assert password not in digest
        assert digest.startswith("pbkdf2:sha256:600000$")
        assert verify_password(digest, password) is True

    def test_wrong_password_rejected(self):
        digest = hash_password("CorrectHorse!Battery#Staple99")
        for wrong_password in (
            "wrong",
            "CorrectHorse!Battery#Staple9",  # truncated
            "CorrectHorse!Battery#Staple99 ",  # trailing space
            " CorrectHorse!Battery#Staple99",  # leading space
            "correcthorse!battery#staple99",  # different case
            "",
        ):
            assert verify_password(digest, wrong_password) is False

    def test_empty_password_roundtrip(self):
        digest = hash_password("")
        assert digest.startswith("pbkdf2:sha256:600000$")
        assert verify_password(digest, "") is True
        assert verify_password(digest, " ") is False

    @pytest.mark.parametrize(
        "unicode_password",
        [
            "pässwörd-ümläüt-éàç",
            "密码测试交通管理2026",
            "🚦🚗🛡️-emoji-pass-🔑",
            "كلمةالمرور١٢٣",
        ],
    )
    def test_unicode_passwords_roundtrip(self, unicode_password: str):
        digest = hash_password(unicode_password)
        assert verify_password(digest, unicode_password) is True
        assert verify_password(digest, unicode_password + "x") is False

    def test_long_password_roundtrip(self):
        long_pw = "A" * 1024 + "!"
        digest = hash_password(long_pw)
        assert verify_password(digest, long_pw) is True
        assert verify_password(digest, "A" * 1024 + "?") is False

    def test_unique_salts_per_hash(self):
        password = "same-password-every-time"
        digest_a = hash_password(password)
        digest_b = hash_password(password)

        assert digest_a != digest_b
        salt_a = digest_a.split("$")[1]
        salt_b = digest_b.split("$")[1]
        assert salt_a != salt_b
        assert verify_password(digest_a, password) is True
        assert verify_password(digest_b, password) is True

    @pytest.mark.parametrize(
        "bad_hash",
        [
            "",
            "not-a-hash",
            "pbkdf2:sha256:notanint$salt$deadbeef",
            "unknown_method$salt$deadbeef",
            "pbkdf2:sha256:600000$salt$",
        ],
    )
    def test_malformed_hashes_return_false(self, bad_hash: str):
        assert verify_password(bad_hash, "anything") is False

    def test_verify_password_catches_value_and_type_errors(self, monkeypatch):
        def raise_type_error(_h, _p):
            raise TypeError("bad type")

        monkeypatch.setattr("core.security.check_password_hash", raise_type_error)
        assert verify_password("any", "any") is False

        def raise_value_error(_h, _p):
            raise ValueError("bad value")

        monkeypatch.setattr("core.security.check_password_hash", raise_value_error)
        assert verify_password("any", "any") is False


# ---------------------------------------------------------------------------
# 2. Role hierarchy
# ---------------------------------------------------------------------------


class TestRoleAllows:
    def test_role_order_constants(self):
        assert ROLE_ORDER == {"viewer": 1, "operator": 2, "admin": 3}

    @pytest.mark.parametrize(
        ("actual", "required", "expected"),
        [
            ("viewer", "viewer", True),
            ("viewer", "operator", False),
            ("viewer", "admin", False),
            ("operator", "viewer", True),
            ("operator", "operator", True),
            ("operator", "admin", False),
            ("admin", "viewer", True),
            ("admin", "operator", True),
            ("admin", "admin", True),
        ],
    )
    def test_known_role_matrix(self, actual: str, required: str, expected: bool):
        assert role_allows(actual, required) is expected

    @pytest.mark.parametrize(
        ("actual", "required", "expected"),
        [
            ("viewer", None, True),
            ("operator", None, True),
            ("admin", None, True),
            ("custom", None, True),
            (None, None, False),
            ("", None, False),
            (None, "viewer", False),
            ("", "viewer", False),
            ("guest", "viewer", False),
            ("admin", "superadmin", False),
            ("superadmin", "superadmin", False),
            ("Admin", "admin", False),
            ("admin", "Admin", False),
        ],
    )
    def test_edge_cases_none_and_unknown_roles(self, actual: str | None, required: str | None, expected: bool):
        assert role_allows(actual, required) is expected


# ---------------------------------------------------------------------------
# 3. UserStore
# ---------------------------------------------------------------------------


class TestUserStore:
    def test_bootstrap_seeds_admin_user_idempotently(self, security_db: Database):
        store = UserStore(security_db, bootstrap_user="root", bootstrap_password="Bootstrap!123")
        assert store.authenticate("root", "Bootstrap!123") == {"username": "root", "role": "admin"}

        # Re-initializing with a different bootstrap password must not overwrite existing user
        store2 = UserStore(security_db, bootstrap_user="root", bootstrap_password="Different!456")
        assert store2.authenticate("root", "Bootstrap!123") == {"username": "root", "role": "admin"}
        assert store2.authenticate("root", "Different!456") is None

    @pytest.mark.parametrize(
        ("bootstrap_user", "bootstrap_password"),
        [
            ("", "SomePass!123"),
            ("admin", ""),
            ("", ""),
        ],
    )
    def test_bootstrap_skipped_when_credentials_empty(
        self, security_db: Database, bootstrap_user: str, bootstrap_password: str
    ):
        UserStore(security_db, bootstrap_user=bootstrap_user, bootstrap_password=bootstrap_password)
        assert security_db.list_users() == []

    def test_authenticate_rejects_unknown_wrong_password_and_inactive(self, security_db: Database):
        store = UserStore(security_db, bootstrap_user="", bootstrap_password="")
        security_db.create_user("alice", hash_password("AlicePass!1"), "operator")

        assert store.authenticate("nonexistent", "AlicePass!1") is None
        assert store.authenticate("alice", "WrongPass!1") is None
        assert store.authenticate("alice", "AlicePass!1") == {"username": "alice", "role": "operator"}

        security_db.set_user_active("alice", False)
        assert store.authenticate("alice", "AlicePass!1") is None

    def test_change_password_updates_hash_and_revokes_only_target_sessions(self, security_db: Database):
        store = UserStore(security_db, bootstrap_user="", bootstrap_password="")
        security_db.create_user("alice", hash_password("OldPass!1"), "operator")
        security_db.create_user("bob", hash_password("BobPass!1"), "viewer")

        alice_sid_1 = security_db.create_session("alice", ttl=3600)
        alice_sid_2 = security_db.create_session("alice", ttl=3600)
        bob_sid = security_db.create_session("bob", ttl=3600)

        assert store.change_password("ghost", "NewPass!2") is False
        assert store.change_password("alice", "NewPass!2") is True

        # Old password rejected, new password accepted
        assert store.authenticate("alice", "OldPass!1") is None
        assert store.authenticate("alice", "NewPass!2") == {"username": "alice", "role": "operator"}

        # All of Alice's active sessions are revoked; Bob's remains active
        assert security_db.get_active_session(alice_sid_1) is None
        assert security_db.get_active_session(alice_sid_2) is None
        assert security_db.get_active_session(bob_sid) is not None


# ---------------------------------------------------------------------------
# 4. RateLimiter
# ---------------------------------------------------------------------------


class TestRateLimiter:
    def test_under_at_and_exceeding_limit(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        # Under and at limit (limit=3)
        assert limiter.allow("client-1", limit=3, window_seconds=60) is True
        assert limiter.allow("client-1", limit=3, window_seconds=60) is True
        assert limiter.allow("client-1", limit=3, window_seconds=60) is True
        # Exceeding limit
        assert limiter.allow("client-1", limit=3, window_seconds=60) is False
        assert limiter.allow("client-1", limit=3, window_seconds=60) is False

    def test_sliding_window_expiration_with_mocked_clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        # Record 3 hits at t=1000, t=1002, t=1005 (window=10)
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        now[0] = 1002.0
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        now[0] = 1005.0
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True

        # Just before oldest entry expires (t=1009.9 -> 1000.0 > 999.9)
        now[0] = 1009.9
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is False

        # Exactly at boundary (t=1010.0 -> 1000.0 <= 1000.0): oldest entry evicted
        now[0] = 1010.0
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        # Bucket now holds [1002.0, 1005.0, 1010.0] -> full again
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is False

        # At t=1012.0, 1002.0 expires -> 1 slot opens
        now[0] = 1012.0
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is False

        # After full window passes, full quota of 3 is restored
        now[0] = 1050.0
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is True
        assert limiter.allow("ip-a", limit=3, window_seconds=10) is False

    def test_rejected_requests_do_not_extend_block_window(self, monkeypatch):
        now = [0.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        assert limiter.allow("ip-b", limit=1, window_seconds=10) is True

        # Spam rejected requests at t=5 and t=9
        now[0] = 5.0
        assert limiter.allow("ip-b", limit=1, window_seconds=10) is False
        now[0] = 9.0
        assert limiter.allow("ip-b", limit=1, window_seconds=10) is False

        # Should still unblock at t=10 (original hit + 10), not t=19
        now[0] = 10.0
        assert limiter.allow("ip-b", limit=1, window_seconds=10) is True

    def test_key_isolation_across_clients_and_buckets(self, monkeypatch):
        now = [50.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        assert limiter.allow("login:10.0.0.1", limit=2, window_seconds=60) is True
        assert limiter.allow("login:10.0.0.1", limit=2, window_seconds=60) is True
        assert limiter.allow("login:10.0.0.1", limit=2, window_seconds=60) is False

        # Different client IP and different bucket for same IP remain unaffected
        assert limiter.allow("login:10.0.0.2", limit=2, window_seconds=60) is True
        assert limiter.allow("upload:10.0.0.1", limit=2, window_seconds=60) is True

        # Resetting one key does not reset another
        limiter.reset("login:10.0.0.2")
        assert limiter.allow("login:10.0.0.1", limit=2, window_seconds=60) is False
        assert limiter.allow("login:10.0.0.2", limit=2, window_seconds=60) is True

    def test_reset_restores_quota_and_handles_missing_key(self, monkeypatch):
        now = [10.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        limiter.reset("never-seen")  # should not raise

        assert limiter.allow("k", limit=1, window_seconds=60) is True
        assert limiter.allow("k", limit=1, window_seconds=60) is False
        limiter.reset("k")
        assert limiter.allow("k", limit=1, window_seconds=60) is True

    def test_zero_limit_and_zero_window_edge_cases(self, monkeypatch):
        now = [25.0]
        monkeypatch.setattr("core.security.time.monotonic", lambda: now[0])

        limiter = RateLimiter()
        assert limiter.allow("zero-limit", limit=0, window_seconds=60) is False
        assert limiter.allow("zero-window", limit=1, window_seconds=0) is True
        assert limiter.allow("zero-window", limit=1, window_seconds=0) is True


# ---------------------------------------------------------------------------
# 5. Client IP resolution
# ---------------------------------------------------------------------------


class TestClientIP:
    def test_untrusted_proxy_ignores_x_forwarded_for(self, security_app: Flask, monkeypatch):
        monkeypatch.delenv("TRAFFIC_TRUST_PROXY", raising=False)
        with security_app.test_request_context(
            "/",
            headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"},
            environ_base={"REMOTE_ADDR": "192.0.2.5"},
        ):
            assert client_ip() == "192.0.2.5"

    @pytest.mark.parametrize("env_value", ["0", "true", "yes", ""])
    def test_non_one_trust_proxy_values_ignore_x_forwarded_for(
        self, security_app: Flask, monkeypatch, env_value: str
    ):
        monkeypatch.setenv("TRAFFIC_TRUST_PROXY", env_value)
        with security_app.test_request_context(
            "/",
            headers={"X-Forwarded-For": "203.0.113.9"},
            environ_base={"REMOTE_ADDR": "192.0.2.5"},
        ):
            assert client_ip() == "192.0.2.5"

    def test_trusted_proxy_extracts_first_forwarded_ip(self, security_app: Flask, monkeypatch):
        monkeypatch.setenv("TRAFFIC_TRUST_PROXY", "1")
        with security_app.test_request_context(
            "/",
            headers={"X-Forwarded-For": " 203.0.113.42 , 10.0.0.1, 10.0.0.2 "},
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
        ):
            assert client_ip() == "203.0.113.42"

    def test_trusted_proxy_falls_back_when_header_missing_or_empty(self, security_app: Flask, monkeypatch):
        monkeypatch.setenv("TRAFFIC_TRUST_PROXY", "1")
        with security_app.test_request_context("/", environ_base={"REMOTE_ADDR": "198.51.100.8"}):
            assert client_ip() == "198.51.100.8"

        with security_app.test_request_context(
            "/", headers={"X-Forwarded-For": ""}, environ_base={"REMOTE_ADDR": "198.51.100.8"}
        ):
            assert client_ip() == "198.51.100.8"

    def test_missing_remote_addr_returns_unknown(self, security_app: Flask, monkeypatch):
        monkeypatch.delenv("TRAFFIC_TRUST_PROXY", raising=False)
        with security_app.test_request_context("/", environ_base={"REMOTE_ADDR": None}):
            assert client_ip() == "unknown"


# ---------------------------------------------------------------------------
# 6. CSRF token generation, validation, expiration, and constant-time check
# ---------------------------------------------------------------------------


class TestCSRF:
    def test_serializer_uses_secret_key_and_csrf_salt(self, security_app: Flask):
        with security_app.test_request_context("/"):
            ser = csrf_serializer()
            assert isinstance(ser, URLSafeTimedSerializer)
            assert ser.salt == b"csrf"
            signed = ser.dumps("payload")
            assert URLSafeTimedSerializer(security_app.config["SECRET_KEY"], salt="csrf").loads(signed) == "payload"

    def test_generate_and_validate_roundtrip_and_session_reuse(self, security_app: Flask):
        with security_app.test_request_context("/"):
            token_1 = generate_csrf()
            raw_1 = session["csrf_token"]
            token_2 = generate_csrf()
            raw_2 = session["csrf_token"]

            assert raw_1 == raw_2
            assert len(raw_1) >= 32
            assert validate_csrf(token_1) is True
            assert validate_csrf(token_2) is True

    def test_distinct_sessions_produce_unique_tokens_and_reject_mismatch(self, security_app: Flask):
        with security_app.test_request_context("/"):
            token_a = generate_csrf()
            raw_a = session["csrf_token"]

        with security_app.test_request_context("/"):
            token_b = generate_csrf()
            raw_b = session["csrf_token"]
            assert raw_a != raw_b
            # Token signed for session A must be rejected in session B
            assert validate_csrf(token_a) is False
            assert validate_csrf(token_b) is True

    @pytest.mark.parametrize("bad_token", [None, "", "not-a-valid-token", "a.b.c"])
    def test_validate_rejects_missing_and_malformed_tokens(self, security_app: Flask, bad_token: str | None):
        with security_app.test_request_context("/"):
            generate_csrf()
            assert validate_csrf(bad_token) is False

    def test_validate_rejects_when_session_has_no_csrf_token(self, security_app: Flask):
        with security_app.test_request_context("/"):
            signed = csrf_serializer().dumps("orphan-token")
            assert "csrf_token" not in session
            assert validate_csrf(signed) is False

    def test_validate_rejects_tampered_wrong_secret_and_wrong_salt(self, security_app: Flask):
        with security_app.test_request_context("/"):
            valid = generate_csrf()
            raw = session["csrf_token"]

            # Flip first character of the signature segment (avoids ignored trailing base64url padding bits)
            prefix, sig = valid.rsplit(".", 1)
            tampered = f"{prefix}.{('A' if sig[0] != 'A' else 'B')}{sig[1:]}"
            assert validate_csrf(tampered) is False

            wrong_secret = URLSafeTimedSerializer("other-secret", salt="csrf").dumps(raw)
            assert validate_csrf(wrong_secret) is False

            wrong_salt = URLSafeTimedSerializer(security_app.config["SECRET_KEY"], salt="other").dumps(raw)
            assert validate_csrf(wrong_salt) is False

    def test_validate_rejects_expired_token(self, security_app: Flask, monkeypatch):
        current_ts = [1_700_000_000]
        monkeypatch.setattr("itsdangerous.timed.TimestampSigner.get_timestamp", lambda self: current_ts[0])

        with security_app.test_request_context("/"):
            token = generate_csrf()
            assert validate_csrf(token) is True

            # Still valid just before 12h (43200s)
            current_ts[0] += 60 * 60 * 12 - 1
            assert validate_csrf(token) is True

            # Expired past 12h
            current_ts[0] += 2
            assert validate_csrf(token) is False

    def test_validate_uses_constant_time_compare_digest(self, security_app: Flask, monkeypatch):
        calls: list[tuple[str, str]] = []
        real_compare = hmac.compare_digest

        def spy_compare(a, b):
            calls.append((a, b))
            return real_compare(a, b)

        monkeypatch.setattr("core.security.hmac.compare_digest", spy_compare)

        with security_app.test_request_context("/"):
            token = generate_csrf()
            expected = session["csrf_token"]
            assert validate_csrf(token) is True
            assert (expected, expected) in calls

            # Also called on mismatched (but validly signed) token
            calls.clear()
            other_signed = csrf_serializer().dumps("different-raw-token")
            assert validate_csrf(other_signed) is False
            assert ("different-raw-token", expected) in calls


# ---------------------------------------------------------------------------
# 7. current_user() session resolution
# ---------------------------------------------------------------------------


class TestCurrentUser:
    def test_returns_active_user_and_memoizes_in_g(self, security_app: Flask, security_db: Database, monkeypatch):
        sid = _create_user_session(security_db, "viewer1", role="viewer")
        lookup_count = [0]
        real_lookup = security_db.get_active_session

        def counting_lookup(session_id):
            lookup_count[0] += 1
            return real_lookup(session_id)

        monkeypatch.setattr(security_db, "get_active_session", counting_lookup)

        with security_app.test_request_context("/"):
            session["sid"] = sid
            first = current_user()
            second = current_user()
            assert first == {"username": "viewer1", "role": "viewer"}
            assert second == first
            assert lookup_count[0] == 1

    def test_missing_sid_returns_none_and_clears_legacy_session(self, security_app: Flask):
        with security_app.test_request_context("/"):
            session["username"] = "legacy-user"
            session["role"] = "admin"
            assert current_user() is None
            assert "username" not in session
            assert "role" not in session

    def test_unknown_revoked_expired_and_deactivated_sessions_clear_session(
        self, security_app: Flask, security_db: Database
    ):
        # Unknown sid
        with security_app.test_request_context("/"):
            session["sid"] = "nonexistent-sid"
            assert current_user() is None
            assert "sid" not in session

        # Revoked sid
        revoked_sid = _create_user_session(security_db, "u_rev", role="operator")
        security_db.revoke_session(revoked_sid)
        with security_app.test_request_context("/"):
            session["sid"] = revoked_sid
            assert current_user() is None
            assert "sid" not in session

        # Expired sid
        expired_sid = _create_user_session(security_db, "u_exp", role="operator", ttl=-10)
        with security_app.test_request_context("/"):
            session["sid"] = expired_sid
            assert current_user() is None
            assert "sid" not in session

        # Deactivated user
        deact_sid = _create_user_session(security_db, "u_deact", role="admin")
        security_db.set_user_active("u_deact", False)
        with security_app.test_request_context("/"):
            session["sid"] = deact_sid
            assert current_user() is None
            assert "sid" not in session

    def test_missing_traffic_extension_returns_none_and_clears_session(self):
        bare_app = Flask(__name__)
        bare_app.config["SECRET_KEY"] = "bare-secret"
        with bare_app.test_request_context("/"):
            session["sid"] = "some-sid"
            assert current_user() is None
            assert "sid" not in session


# ---------------------------------------------------------------------------
# 8. _wants_json() helper
# ---------------------------------------------------------------------------


class TestWantsJson:
    def test_api_path_wants_json(self, security_app: Flask):
        with security_app.test_request_context("/api/status", headers={"Accept": "text/html"}):
            assert _wants_json() is True

    def test_accept_json_header_wants_json(self, security_app: Flask):
        with security_app.test_request_context("/dashboard", headers={"Accept": "application/json"}):
            assert _wants_json() is True

    def test_json_content_type_wants_json(self, security_app: Flask):
        with security_app.test_request_context("/dashboard", method="POST", json={"a": 1}):
            assert _wants_json() is True

    def test_html_browser_request_does_not_want_json(self, security_app: Flask):
        with security_app.test_request_context("/dashboard", headers={"Accept": "text/html"}):
            assert _wants_json() is False


# ---------------------------------------------------------------------------
# 9. login_required decorator
# ---------------------------------------------------------------------------


class TestLoginRequired:
    def test_unauthenticated_html_redirects_to_login_with_next(self, security_app: Flask):
        client = security_app.test_client()
        resp = client.get("/html-any", headers={"Accept": "text/html"})
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login?next=/html-any")

    def test_unauthenticated_api_returns_401_json(self, security_app: Flask):
        client = security_app.test_client()
        resp = client.get("/api/protected")
        assert resp.status_code == 401
        assert resp.get_json() == {"error": "authentication required"}

    def test_unauthenticated_html_route_with_json_accept_returns_401(self, security_app: Flask):
        client = security_app.test_client()
        resp = client.get("/html-any", headers={"Accept": "application/json"})
        assert resp.status_code == 401
        assert resp.get_json() == {"error": "authentication required"}

    def test_single_role_enforcement_html_and_api(self, security_app: Flask, security_db: Database):
        viewer_sid = _create_user_session(security_db, "v_user", role="viewer")
        op_sid = _create_user_session(security_db, "o_user", role="operator")

        viewer_client = security_app.test_client()
        with viewer_client.session_transaction() as sess:
            sess["sid"] = viewer_sid

        html_resp = viewer_client.get("/html-operator", headers={"Accept": "text/html"})
        assert html_resp.status_code == 403
        assert "Forbidden" in html_resp.get_data(as_text=True)

        api_resp = viewer_client.get("/api/operator-only")
        assert api_resp.status_code == 403
        assert api_resp.get_json() == {"error": "insufficient role", "required": "operator"}

        op_client = security_app.test_client()
        with op_client.session_transaction() as sess:
            sess["sid"] = op_sid

        assert op_client.get("/html-operator").status_code == 200
        assert op_client.get("/api/operator-only").status_code == 200

    def test_iterable_roles_picks_lowest_required_role(self, security_app: Flask, security_db: Database):
        viewer_sid = _create_user_session(security_db, "v_multi", role="viewer")
        op_sid = _create_user_session(security_db, "o_multi", role="operator")
        admin_sid = _create_user_session(security_db, "a_multi", role="admin")

        for sid, expected_status in [(viewer_sid, 403), (op_sid, 200), (admin_sid, 200)]:
            client = security_app.test_client()
            with client.session_transaction() as sess:
                sess["sid"] = sid
            resp = client.get("/api/multi-role")
            assert resp.status_code == expected_status
            if expected_status == 403:
                assert resp.get_json() == {"error": "insufficient role", "required": "operator"}

    def test_empty_roles_allows_any_authenticated_user(self, security_app: Flask, security_db: Database):
        viewer_sid = _create_user_session(security_db, "v_empty", role="viewer")
        client = security_app.test_client()
        with client.session_transaction() as sess:
            sess["sid"] = viewer_sid
        assert client.get("/api/empty-roles").status_code == 200

    def test_unknown_required_role_blocks_even_admin(self, security_app: Flask, security_db: Database):
        admin_sid = _create_user_session(security_db, "a_unknown", role="admin")
        client = security_app.test_client()
        with client.session_transaction() as sess:
            sess["sid"] = admin_sid
        resp = client.get("/api/unknown-role")
        assert resp.status_code == 403
        assert resp.get_json() == {"error": "insufficient role", "required": "superadmin"}

    def test_preserves_wrapped_function_metadata(self):
        @login_required("admin")
        def sample_view():
            """Sample docstring."""
            return "ok"

        assert sample_view.__name__ == "sample_view"
        assert sample_view.__doc__ == "Sample docstring."


# ---------------------------------------------------------------------------
# 10. api_auth decorator (API key + session fallback)
# ---------------------------------------------------------------------------


class TestApiAuth:
    def test_valid_api_key_grants_operator_access_and_uses_compare_digest(
        self, security_app: Flask, monkeypatch
    ):
        calls: list[tuple[str, str]] = []
        real_compare = hmac.compare_digest

        def spy_compare(a, b):
            calls.append((a, b))
            return real_compare(a, b)

        monkeypatch.setattr("core.security.hmac.compare_digest", spy_compare)

        client = security_app.test_client()
        resp = client.get("/api/machine", headers={"X-API-Key": "unit-test-api-key"})
        assert resp.status_code == 200
        assert resp.get_json() == {"user": {"username": "api-client", "role": "operator"}}
        assert calls == [("unit-test-api-key", "unit-test-api-key")]

    def test_invalid_or_missing_api_key_without_session_returns_401(self, security_app: Flask):
        client = security_app.test_client()
        assert client.get("/api/machine").status_code == 401
        assert client.get("/api/machine", headers={"X-API-Key": "wrong-key"}).status_code == 401
        assert client.get("/api/machine", headers={"X-API-Key": ""}).status_code == 401

    def test_empty_configured_api_key_never_authenticates(self, security_app: Flask):
        security_app.config["API_KEY"] = ""
        client = security_app.test_client()
        assert client.get("/api/machine", headers={"X-API-Key": ""}).status_code == 401
        assert client.get("/api/machine", headers={"X-API-Key": "anything"}).status_code == 401

    def test_session_fallback_without_or_with_wrong_api_key(self, security_app: Flask, security_db: Database):
        sid = _create_user_session(security_db, "sess_user", role="viewer")
        client = security_app.test_client()
        with client.session_transaction() as sess:
            sess["sid"] = sid

        resp_no_key = client.get("/api/machine")
        assert resp_no_key.status_code == 200
        assert resp_no_key.get_json() == {"user": {"username": "sess_user", "role": "viewer"}}

        resp_wrong_key = client.get("/api/machine", headers={"X-API-Key": "wrong-key"})
        assert resp_wrong_key.status_code == 200
        assert resp_wrong_key.get_json() == {"user": {"username": "sess_user", "role": "viewer"}}


# ---------------------------------------------------------------------------
# 11. require_csrf decorator
# ---------------------------------------------------------------------------


class TestRequireCsrf:
    def test_accepts_valid_header_or_form_token(self, security_app: Flask):
        client = security_app.test_client()

        with client.session_transaction() as sess:
            sess["csrf_token"] = "fixed-raw-token"
        with security_app.test_request_context("/"):
            valid_signed = csrf_serializer().dumps("fixed-raw-token")

        resp_header = client.post("/api/csrf-protected", headers={"X-CSRF-Token": valid_signed})
        assert resp_header.status_code == 200
        assert resp_header.get_json() == {"ok": True}

        resp_form = client.post("/api/csrf-protected", data={"csrf_token": valid_signed})
        assert resp_form.status_code == 200
        assert resp_form.get_json() == {"ok": True}

    def test_rejects_missing_or_invalid_csrf_token(self, security_app: Flask):
        client = security_app.test_client()
        with client.session_transaction() as sess:
            sess["csrf_token"] = "fixed-raw-token"

        resp_missing = client.post("/api/csrf-protected")
        assert resp_missing.status_code == 403
        assert resp_missing.get_json() == {"error": "invalid or missing CSRF token"}

        resp_bad_header = client.post("/api/csrf-protected", headers={"X-CSRF-Token": "bad"})
        assert resp_bad_header.status_code == 403

        resp_bad_form = client.post("/api/csrf-protected", data={"csrf_token": "bad"})
        assert resp_bad_form.status_code == 403

    def test_header_takes_precedence_over_form_field(self, security_app: Flask):
        client = security_app.test_client()
        with client.session_transaction() as sess:
            sess["csrf_token"] = "fixed-raw-token"
        with security_app.test_request_context("/"):
            valid_signed = csrf_serializer().dumps("fixed-raw-token")

        # Invalid header overrides valid form field -> rejected
        resp = client.post(
            "/api/csrf-protected",
            headers={"X-CSRF-Token": "invalid"},
            data={"csrf_token": valid_signed},
        )
        assert resp.status_code == 403
