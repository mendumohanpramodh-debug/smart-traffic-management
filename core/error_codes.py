"""Centralized machine-readable API error codes and RFC-7807-style error responses.

This module is intentionally 100% Python standard-library only so it can be
imported safely by core services, workers, and Flask routes without pulling
in heavy vision or web dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

__all__ = [
    "APIError",
    "ERROR_HTTP_STATUS",
    "ErrorCode",
    "build_error_response",
    "resolve_error_code",
]


class ErrorCode(str, Enum):
    """Standardized machine-readable application error codes."""

    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    RATE_LIMITED = "RATE_LIMITED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    DATABASE_ERROR = "DATABASE_ERROR"
    DETECTOR_UNAVAILABLE = "DETECTOR_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"

    def __str__(self) -> str:
        return self.value


ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.VALIDATION_ERROR: 400,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.CONFLICT: 409,
    ErrorCode.PAYLOAD_TOO_LARGE: 413,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: 415,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.DATABASE_ERROR: 500,
    ErrorCode.SERVICE_UNAVAILABLE: 503,
    ErrorCode.DETECTOR_UNAVAILABLE: 503,
}

_DEFAULT_SAFE_MESSAGE = "An internal error occurred."
_REDACTED_VALUE = "[redacted]"
_MAX_DETAIL_DEPTH = 8
_FORBIDDEN_DETAIL_KEYS = frozenset(
    {
        "traceback",
        "stack",
        "stack_trace",
        "stacktrace",
        "exc_info",
    }
)
_TRACEBACK_MARKERS = (
    "Traceback (most recent call last):",
    '\n  File "',
    '\r\n  File "',
)


def resolve_error_code(code: ErrorCode | str) -> ErrorCode:
    """Resolve an ``ErrorCode`` or string to a canonical ``ErrorCode``.

    Unknown or malformed codes fall back to ``ErrorCode.INTERNAL_ERROR``.
    """
    if isinstance(code, ErrorCode):
        return code
    if isinstance(code, str):
        normalized = code.strip().upper()
        if normalized:
            try:
                return ErrorCode(normalized)
            except ValueError:
                return ErrorCode.INTERNAL_ERROR
    return ErrorCode.INTERNAL_ERROR


def _contains_traceback(text: str) -> bool:
    """Return True if *text* appears to contain a Python stack trace."""
    return any(marker in text for marker in _TRACEBACK_MARKERS)


def _sanitize_message(message: str, code: ErrorCode) -> str:
    """Return a clean single-purpose error message free of stack traces."""
    if not isinstance(message, str):
        return _DEFAULT_SAFE_MESSAGE
    cleaned = message.strip()
    if not cleaned:
        return f"{code.value.replace('_', ' ').capitalize()}."
    if _contains_traceback(cleaned):
        return _DEFAULT_SAFE_MESSAGE
    return cleaned


def _sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively convert *value* into a JSON-serializable, stack-trace-free value."""
    if _depth >= _MAX_DETAIL_DEPTH:
        return str(value) if not _contains_traceback(str(value)) else _REDACTED_VALUE

    if value is None or isinstance(value, (bool, int)):
        return value

    if isinstance(value, float):
        # Avoid non-standard JSON NaN/Infinity values.
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value

    if isinstance(value, Enum):
        return _sanitize_value(value.value, _depth=_depth + 1)

    if isinstance(value, str):
        return _REDACTED_VALUE if _contains_traceback(value) else value

    if isinstance(value, BaseException):
        return type(value).__name__

    if isinstance(value, dict):
        sanitized_dict: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _FORBIDDEN_DETAIL_KEYS:
                continue
            sanitized_dict[key_str] = _sanitize_value(item, _depth=_depth + 1)
        return sanitized_dict

    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, _depth=_depth + 1) for item in value]

    if isinstance(value, (set, frozenset)):
        items = [_sanitize_value(item, _depth=_depth + 1) for item in value]
        return sorted(items, key=lambda x: str(x))

    text = str(value)
    return _REDACTED_VALUE if _contains_traceback(text) else text


def _sanitize_details(details: dict[str, Any] | None) -> dict[str, Any] | None:
    """Sanitize optional error details dictionary and strip stack trace keys."""
    if details is None:
        return None
    if not isinstance(details, dict):
        return {"value": _sanitize_value(details)}
    sanitized = _sanitize_value(details)
    return sanitized if sanitized else None


def _build_payload(
    *,
    code: ErrorCode,
    message: str,
    status_code: int,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    """Assemble the canonical RFC-7807-style error response payload."""
    error_body: dict[str, Any] = {
        "code": code.value,
        "message": _sanitize_message(message, code),
        "status": int(status_code),
    }

    sanitized_details = _sanitize_details(details)
    if sanitized_details is not None:
        error_body["details"] = sanitized_details

    if isinstance(request_id, str) and request_id.strip():
        error_body["request_id"] = request_id.strip()

    if isinstance(instance, str) and instance.strip():
        error_body["instance"] = instance.strip()

    return {"error": error_body}


@dataclass(eq=False)
class APIError(Exception):
    """Structured application error carrying a machine-readable code and HTTP status."""

    code: ErrorCode
    message: str
    status_code: int | None = None
    details: dict[str, Any] | None = None
    instance: str | None = None

    def __post_init__(self) -> None:
        self.code = resolve_error_code(self.code)
        self.message = _sanitize_message(self.message, self.code)
        if self.status_code is None:
            self.status_code = ERROR_HTTP_STATUS[self.code]
        else:
            self.status_code = int(self.status_code)
        super().__init__(self.message)

    def to_dict(
        self,
        request_id: str | None = None,
        *,
        instance: str | None = None,
    ) -> dict[str, Any]:
        """Serialize the error into an RFC-7807-style JSON-safe dictionary."""
        resolved_instance = instance if instance is not None else self.instance
        assert self.status_code is not None
        return _build_payload(
            code=self.code,
            message=self.message,
            status_code=self.status_code,
            details=self.details,
            request_id=request_id,
            instance=resolved_instance,
        )

    def to_response(
        self,
        request_id: str | None = None,
        *,
        instance: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Return a ``(payload, status_code)`` tuple suitable for Flask responses."""
        assert self.status_code is not None
        return self.to_dict(request_id=request_id, instance=instance), self.status_code


def build_error_response(
    code: ErrorCode | str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
    instance: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Build a ``(payload, http_status)`` tuple suitable for ``jsonify(payload), status``.

    Unknown string error codes fall back to ``ErrorCode.INTERNAL_ERROR`` (HTTP 500).
    Stack traces and traceback keys in ``message`` or ``details`` are sanitized so
    internal implementation details are never exposed to API callers.
    """
    resolved_code = resolve_error_code(code)
    status_code = ERROR_HTTP_STATUS[resolved_code]
    payload = _build_payload(
        code=resolved_code,
        message=message,
        status_code=status_code,
        details=details,
        request_id=request_id,
        instance=instance,
    )
    return payload, status_code
