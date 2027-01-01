"""Unit tests for the standalone fine-grained RBAC module (core.rbac)."""

from __future__ import annotations

import json

import pytest
from flask import Flask, g, jsonify

from core.rbac import (
    DEFAULT_ROLE_PERMISSIONS,
    Permission,
    PermissionDeniedError,
    RBACPolicy,
    Role,
    require_permission,
)


EXPECTED_MATRIX: dict[Role, set[Permission]] = {
    Role.VIEWER: {
        Permission.VIEW_DASHBOARD,
        Permission.VIEW_METRICS,
        Permission.VIEW_VIOLATIONS,
    },
    Role.OPERATOR: {
        Permission.VIEW_DASHBOARD,
        Permission.VIEW_METRICS,
        Permission.VIEW_VIOLATIONS,
        Permission.EXPORT_DATA,
        Permission.UPLOAD_VIDEO,
        Permission.OVERRIDE_SIGNAL,
        Permission.TRIGGER_EMERGENCY,
        Permission.MANAGE_ZONES,
    },
    Role.ADMIN: set(Permission),
}


class TestRoleHierarchyAndDefaults:
    def test_strict_monotonic_hierarchy(self):
        viewer = DEFAULT_ROLE_PERMISSIONS[Role.VIEWER]
        operator = DEFAULT_ROLE_PERMISSIONS[Role.OPERATOR]
        admin = DEFAULT_ROLE_PERMISSIONS[Role.ADMIN]

        assert viewer < operator < admin
        assert admin == frozenset(Permission)

    def test_all_roles_and_permissions_present(self):
        assert set(Role) == {Role.VIEWER, Role.OPERATOR, Role.ADMIN}
        assert set(DEFAULT_ROLE_PERMISSIONS.keys()) == set(Role)
        assert len(Permission) == 11
        for perms in DEFAULT_ROLE_PERMISSIONS.values():
            assert isinstance(perms, frozenset)

    @pytest.mark.parametrize("role", list(Role))
    @pytest.mark.parametrize("permission", list(Permission))
    def test_every_role_permission_pair(self, role: Role, permission: Permission):
        policy = RBACPolicy()
        expected = permission in EXPECTED_MATRIX[role]

        assert policy.has_permission(role, permission) is expected
        assert policy.has_permission(role.value, permission.value) is expected
        assert (permission in policy.permissions_for(role)) is expected

        if expected:
            policy.check(role, permission)
        else:
            with pytest.raises(PermissionDeniedError) as exc_info:
                policy.check(role, permission)
            assert exc_info.value.role == role
            assert exc_info.value.permission == permission
            assert permission.value in str(exc_info.value)


class TestNormalizationAndUnknownRoles:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (Role.VIEWER, Role.VIEWER),
            ("viewer", Role.VIEWER),
            ("VIEWER", Role.VIEWER),
            ("  Operator  ", Role.OPERATOR),
            ("AdMiN", Role.ADMIN),
        ],
    )
    def test_normalize_role_valid(self, raw, expected):
        policy = RBACPolicy()
        assert policy.normalize_role(raw) is expected
        assert RBACPolicy.normalize_role(raw) is expected

    @pytest.mark.parametrize("bad_role", ["", "   ", "superuser", "guest", "root", None, 123])
    def test_normalize_role_rejects_unknown(self, bad_role):
        policy = RBACPolicy()
        with pytest.raises(ValueError, match="Unknown role"):
            policy.normalize_role(bad_role)

    @pytest.mark.parametrize("bad_role", ["", "superuser", "guest", None, 42])
    def test_unknown_role_rejected_in_policy_methods(self, bad_role):
        policy = RBACPolicy()
        assert policy.has_permission(bad_role, Permission.VIEW_DASHBOARD) is False
        with pytest.raises(PermissionDeniedError):
            policy.check(bad_role, Permission.VIEW_DASHBOARD)
        with pytest.raises(ValueError, match="Unknown role"):
            policy.permissions_for(bad_role)

    def test_unknown_permission_raises_value_error(self):
        policy = RBACPolicy()
        with pytest.raises(ValueError, match="Unknown permission"):
            policy.has_permission(Role.ADMIN, "delete_everything")
        with pytest.raises(ValueError, match="Unknown permission"):
            policy.check(Role.ADMIN, "delete_everything")


class TestCustomPolicyAndSerialization:
    def test_custom_policy_overrides_defaults(self):
        custom = RBACPolicy(
            {
                Role.VIEWER: {Permission.VIEW_DASHBOARD, Permission.EXPORT_DATA},
                "operator": ["view_dashboard", "manage_zones"],
            }
        )

        assert custom.has_permission(Role.VIEWER, Permission.EXPORT_DATA) is True
        assert custom.has_permission(Role.VIEWER, Permission.VIEW_METRICS) is False
        assert custom.has_permission(Role.OPERATOR, Permission.MANAGE_ZONES) is True
        assert custom.has_permission(Role.OPERATOR, Permission.OVERRIDE_SIGNAL) is False
        # Role omitted from custom policy has no permissions.
        assert custom.permissions_for(Role.ADMIN) == frozenset()
        assert custom.has_permission(Role.ADMIN, Permission.MANAGE_SYSTEM) is False

        # Default policy remains untouched.
        default_policy = RBACPolicy()
        assert default_policy.has_permission(Role.VIEWER, Permission.EXPORT_DATA) is False
        assert default_policy.has_permission(Role.ADMIN, Permission.MANAGE_SYSTEM) is True

    def test_to_dict_json_serializable(self):
        policy = RBACPolicy()
        matrix = policy.to_dict()

        assert list(matrix.keys()) == ["viewer", "operator", "admin"]
        assert matrix["viewer"] == ["view_dashboard", "view_metrics", "view_violations"]
        assert set(matrix["admin"]) == {p.value for p in Permission}
        for perms in matrix.values():
            assert perms == sorted(perms)

        encoded = json.dumps(matrix)
        decoded = json.loads(encoded)
        assert decoded == matrix


class TestRequirePermissionDecorator:
    def _make_app(self, *, policy: RBACPolicy | None = None) -> Flask:
        app = Flask(__name__)
        app.config["SECRET_KEY"] = "test-secret"
        app.config["TESTING"] = True

        @app.route("/api/override", methods=["POST"])
        @require_permission(Permission.OVERRIDE_SIGNAL, policy=policy)
        def override_signal():
            return jsonify({"status": "overridden"}), 200

        @app.route("/api/users", methods=["GET"])
        @require_permission(
            Permission.MANAGE_USERS,
            policy=policy,
            role_getter=lambda: app.config.get("TEST_ROLE"),
        )
        def manage_users():
            return jsonify({"users": ["admin"]}), 200

        return app

    def test_unauthenticated_returns_401(self):
        app = self._make_app()
        client = app.test_client()

        resp = client.post("/api/override")
        assert resp.status_code == 401
        assert resp.get_json() == {
            "error": "authentication required",
            "required_permission": Permission.OVERRIDE_SIGNAL.value,
        }

        # Explicit None / blank role from custom role_getter also returns 401.
        app.config["TEST_ROLE"] = None
        resp_none = client.get("/api/users")
        assert resp_none.status_code == 401

        app.config["TEST_ROLE"] = "   "
        resp_blank = client.get("/api/users")
        assert resp_blank.status_code == 401

    def test_insufficient_or_unknown_role_returns_403(self):
        app = self._make_app()
        client = app.test_client()

        # Viewer lacks OVERRIDE_SIGNAL (via session role).
        with client.session_transaction() as sess:
            sess["role"] = Role.VIEWER.value
        resp = client.post("/api/override")
        assert resp.status_code == 403
        assert resp.get_json() == {
            "error": "forbidden",
            "required_permission": Permission.OVERRIDE_SIGNAL.value,
        }

        # Operator lacks MANAGE_USERS (via custom role_getter).
        app.config["TEST_ROLE"] = Role.OPERATOR
        resp_op = client.get("/api/users")
        assert resp_op.status_code == 403
        assert resp_op.get_json() == {
            "error": "forbidden",
            "required_permission": Permission.MANAGE_USERS.value,
        }

        # Unknown role fails closed with 403.
        app.config["TEST_ROLE"] = "superadmin"
        resp_unknown = client.get("/api/users")
        assert resp_unknown.status_code == 403
        assert resp_unknown.get_json() == {
            "error": "forbidden",
            "required_permission": Permission.MANAGE_USERS.value,
        }

    def test_authorized_role_returns_200(self):
        app = self._make_app()

        @app.before_request
        def inject_user():
            if "X-Test-Role" in app.config:
                g.user = {"username": "ops", "role": app.config["X-Test-Role"]}

        client = app.test_client()

        # Authorized via g.user["role"].
        app.config["X-Test-Role"] = "operator"
        resp = client.post("/api/override")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "overridden"}

        # Authorized via custom role_getter.
        app.config["TEST_ROLE"] = Role.ADMIN
        resp_admin = client.get("/api/users")
        assert resp_admin.status_code == 200
        assert resp_admin.get_json() == {"users": ["admin"]}

    def test_decorator_respects_custom_policy(self):
        custom_policy = RBACPolicy(
            {
                Role.VIEWER: {Permission.OVERRIDE_SIGNAL},
                Role.OPERATOR: set(),
                Role.ADMIN: {Permission.MANAGE_USERS},
            }
        )
        app = self._make_app(policy=custom_policy)
        client = app.test_client()

        with client.session_transaction() as sess:
            sess["role"] = "viewer"
        assert client.post("/api/override").status_code == 200

        with client.session_transaction() as sess:
            sess["role"] = "operator"
        resp = client.post("/api/override")
        assert resp.status_code == 403
        assert resp.get_json() == {
            "error": "forbidden",
            "required_permission": Permission.OVERRIDE_SIGNAL.value,
        }

    def test_decorator_rejects_invalid_permission_at_definition_time(self):
        with pytest.raises(ValueError, match="Unknown permission"):
            require_permission("not_a_real_permission")
