"""Shared helpers for security test modules.

Security tests are split by concern to avoid merge contention:
* ``tests/test_security_auth.py`` — passwords, RBAC, CSRF, rate limiting, and redirect validation
* ``tests/test_security_sessions.py`` — session lifecycle, revocation, role updates, and replay protection
* ``tests/test_security_redaction.py`` — credential redaction in API responses and logs
"""

from __future__ import annotations

import re


def _extract_login_form(html: str) -> tuple[str, str]:
    action_match = re.search(r'<form[^>]+action="([^"]+)"', html)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert action_match, "login form is missing an action attribute"
    assert csrf_match, "login form is missing a CSRF token"
    return action_match.group(1), csrf_match.group(1)


__all__ = ["_extract_login_form"]
