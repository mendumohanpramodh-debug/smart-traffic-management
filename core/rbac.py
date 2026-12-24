"""Fine-grained Role-Based Access Control (RBAC) for Smart Traffic Management.

This module is standalone and uses only the Python standard library at import
time. Optional Flask integration is provided lazily inside
:func:`require_permission`.
"""

from __future__ import annotations

from enum import Enum
from functools import wraps
from typing import Any, Callable, Iterable, Mapping


class Role(str, Enum):
    """Canonical user roles in ascending privilege order."""

    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


class Permission(str, Enum):
    """Fine-grained capabilities for Smart Traffic Management operations."""

    VIEW_DASHBOARD = "view_dashboard"
    VIEW_METRICS = "view_metrics"
    VIEW_VIOLATIONS = "view_violations"
    EXPORT_DATA = "export_data"
    UPLOAD_VIDEO = "upload_video"
    OVERRIDE_SIGNAL = "override_signal"
    TRIGGER_EMERGENCY = "trigger_emergency"
    MANAGE_ZONES = "manage_zones"
    MANAGE_USERS = "manage_users"
    MANAGE_API_KEYS = "manage_api_keys"
    MANAGE_SYSTEM = "manage_system"


_VIEWER_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        Permission.VIEW_DASHBOARD,
        Permission.VIEW_METRICS,
        Permission.VIEW_VIOLATIONS,
    }
)

_OPERATOR_PERMISSIONS: frozenset[Permission] = _VIEWER_PERMISSIONS | frozenset(
    {
        Permission.EXPORT_DATA,
        Permission.UPLOAD_VIDEO,
        Permission.OVERRIDE_SIGNAL,
        Permission.TRIGGER_EMERGENCY,
        Permission.MANAGE_ZONES,
    }
)

_ADMIN_PERMISSIONS: frozenset[Permission] = _OPERATOR_PERMISSIONS | frozenset(
    {
        Permission.MANAGE_USERS,
        Permission.MANAGE_API_KEYS,
        Permission.MANAGE_SYSTEM,
    }
)

DEFAULT_ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.VIEWER: _VIEWER_PERMISSIONS,
    Role.OPERATOR: _OPERATOR_PERMISSIONS,
    Role.ADMIN: _ADMIN_PERMISSIONS,
}


class PermissionDeniedError(PermissionError):
    """Raised when a role lacks a required permission."""

    def __init__(self, role: Role | str | None, permission: Permission) -> None:
        self.role = role
        self.permission = permission
        role_label = role.value if isinstance(role, Role) else repr(role)
        super().__init__(
            f"Role {role_label} does not have required permission '{permission.value}'"
        )


class RBACPolicy:
    """Evaluates fine-grained permission checks against a role-permission matrix."""

    def __init__(
        self,
        role_permissions: Mapping[Role | str, Iterable[Permission | str]] | None = None,
    ) -> None:
        source = DEFAULT_ROLE_PERMISSIONS if role_permissions is None else role_permissions
        self._role_permissions: dict[Role, frozenset[Permission]] = {
            self.normalize_role(role): frozenset(
                self.normalize_permission(perm) for perm in perms
            )
            for role, perms in source.items()
        }

    @staticmethod
    def normalize_role(value: Role | str) -> Role:
        """Normalize a :class:`Role` or role name string into a :class:`Role`.

        Raises :class:`ValueError` for unknown or non-string/non-Role values.
        """
        if isinstance(value, Role):
            return value
        if isinstance(value, str):
            cleaned = value.strip().lower()
            try:
                return Role(cleaned)
            except ValueError as exc:
                raise ValueError(f"Unknown role: {value!r}") from exc
        raise ValueError(f"Unknown role: {value!r}")

    @staticmethod
    def normalize_permission(value: Permission | str) -> Permission:
        """Normalize a :class:`Permission` or permission name string."""
        if isinstance(value, Permission):
            return value
        if isinstance(value, str):
            cleaned = value.strip().lower()
            try:
                return Permission(cleaned)
            except ValueError as exc:
                raise ValueError(f"Unknown permission: {value!r}") from exc
        raise ValueError(f"Unknown permission: {value!r}")

    def permissions_for(self, role: Role | str) -> frozenset[Permission]:
        """Return the immutable permission set granted to ``role``."""
        normalized = self.normalize_role(role)
        return self._role_permissions.get(normalized, frozenset())

    def has_permission(
        self,
        role: Role | str | None,
        permission: Permission | str,
    ) -> bool:
        """Return ``True`` if ``role`` is granted ``permission``, else ``False``.

        Fails closed (returns ``False``) for ``None`` or unknown roles.
        """
        perm = self.normalize_permission(permission)
        if role is None:
            return False
        try:
            normalized = self.normalize_role(role)
        except ValueError:
            return False
        return perm in self._role_permissions.get(normalized, frozenset())

    def check(
        self,
        role: Role | str | None,
        permission: Permission | str,
    ) -> None:
        """Assert that ``role`` holds ``permission`` or raise :class:`PermissionDeniedError`."""
        perm = self.normalize_permission(permission)
        if not self.has_permission(role, perm):
            raise PermissionDeniedError(role=role, permission=perm)

    def to_dict(self) -> dict[str, list[str]]:
        """Return a deterministic, JSON-serializable role-to-permissions mapping."""
        return {
            role.value: sorted(perm.value for perm in self._role_permissions[role])
            for role in Role
            if role in self._role_permissions
        }


DEFAULT_POLICY = RBACPolicy()


def _default_flask_role_getter() -> Role | str | None:
    """Resolve the active caller's role from Flask's ``g`` or ``session``."""
    from flask import g, session

    user = getattr(g, "user", None)
    if isinstance(user, Mapping):
        role = user.get("role")
        if role is not None:
            return role
    g_role = getattr(g, "role", None)
    if g_role is not None:
        return g_role
    return session.get("role")


def require_permission(
    permission: Permission | str,
    *,
    policy: RBACPolicy | None = None,
    role_getter: Callable[[], Any] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Flask-compatible route decorator enforcing a fine-grained RBAC permission.

    - Returns HTTP 401 JSON when no authenticated role is present.
    - Returns HTTP 403 JSON ``{"error": "forbidden", "required_permission": ...}``
      when the resolved role is unknown or lacks ``permission``.
    - Invokes the wrapped view when authorized.
    """
    required = RBACPolicy.normalize_permission(permission)
    active_policy = policy if policy is not None else DEFAULT_POLICY
    resolve_role = role_getter if role_getter is not None else _default_flask_role_getter

    def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            from flask import jsonify

            raw_role = resolve_role()
            if raw_role is None or (isinstance(raw_role, str) and not raw_role.strip()):
                return (
                    jsonify(
                        {
                            "error": "authentication required",
                            "required_permission": required.value,
                        }
                    ),
                    401,
                )

            if not active_policy.has_permission(raw_role, required):
                return (
                    jsonify(
                        {
                            "error": "forbidden",
                            "required_permission": required.value,
                        }
                    ),
                    403,
                )

            return view(*args, **kwargs)

        return wrapped

    return decorator


__all__ = [
    "DEFAULT_POLICY",
    "DEFAULT_ROLE_PERMISSIONS",
    "Permission",
    "PermissionDeniedError",
    "RBACPolicy",
    "Role",
    "require_permission",
]
