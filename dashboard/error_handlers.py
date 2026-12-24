"""Standardized JSON error handlers for ``/api/*`` routes.

Intercepts common HTTP error codes on API paths and returns a uniform,
production-safe JSON envelope while preserving existing HTML error pages
and redirects for non-API browser routes.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Callable

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException, InternalServerError, default_exceptions

logger = logging.getLogger("traffic.web")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Status code -> (short machine-readable error code, safe default human-readable message)
API_ERROR_SPEC: dict[int, tuple[str, str]] = {
    400: ("bad_request", "The request could not be understood or was malformed."),
    401: ("unauthorized", "Authentication is required to access this resource."),
    403: ("forbidden", "You do not have permission to access this resource."),
    404: ("not_found", "The requested API endpoint or resource was not found."),
    405: ("method_not_allowed", "The HTTP method is not allowed for this endpoint."),
    413: ("payload_too_large", "The request payload exceeds the maximum allowed size."),
    429: ("too_many_requests", "Too many requests. Please try again later."),
    500: ("internal_server_error", "An internal server error occurred."),
}


def _is_api_request() -> bool:
    """Return True when the active request targets an ``/api/*`` path."""
    path = request.path or ""
    return path == "/api" or path.startswith("/api/")


def _get_request_id() -> str:
    """Return a safe request identifier for error correlation."""
    existing = getattr(g, "request_id", None)
    if isinstance(existing, str) and _REQUEST_ID_RE.match(existing):
        return existing

    incoming = (request.headers.get("X-Request-ID") or "").strip()
    if incoming and _REQUEST_ID_RE.match(incoming):
        request_id = incoming
    else:
        request_id = uuid.uuid4().hex

    g.request_id = request_id
    return request_id


def _safe_message(status_code: int, exc: Exception, default_message: str) -> str:
    """Return a human-readable message that never leaks internals on 500."""
    if status_code >= 500:
        return default_message
    if isinstance(exc, HTTPException):
        description = exc.description
        default_cls_desc = type(exc).description
        if isinstance(description, str) and description.strip() and description != default_cls_desc:
            return description.strip()
    return default_message


def _build_api_error_response(status_code: int, exc: Exception) -> Response:
    error_code, default_message = API_ERROR_SPEC[status_code]
    request_id = _get_request_id()

    if status_code >= 500:
        original = getattr(exc, "original_exception", None) or exc
        logger.exception(
            "unhandled API error (request_id=%s, path=%s): %s",
            request_id,
            request.path,
            original,
            exc_info=original if isinstance(original, BaseException) else True,
        )

    payload: dict[str, Any] = {
        "error": error_code,
        "message": _safe_message(status_code, exc, default_message),
        "status": status_code,
        "path": request.path,
        "request_id": request_id,
    }
    response = jsonify(payload)
    response.status_code = status_code
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Request-ID"] = request_id

    if status_code == 405 and isinstance(exc, HTTPException) and getattr(exc, "valid_methods", None):
        response.headers.setdefault("Allow", ", ".join(sorted(exc.valid_methods)))

    return response


def _existing_handler(app: Flask, status_code: int) -> Callable[[Any], Any] | None:
    exc_class = default_exceptions.get(status_code)
    if exc_class is None:
        return None
    handler = app.error_handler_spec.get(None, {}).get(status_code, {}).get(exc_class)
    if handler is not None and getattr(handler, "_is_api_error_handler", False):
        return getattr(handler, "_previous_handler", None)
    return handler


def register_api_error_handlers(app: Flask) -> None:
    """Register standardized JSON error handlers for ``/api/*`` routes on ``app``.

    Non-API routes continue to use any previously registered Flask error
    handlers (such as HTML templates or login redirects) or Werkzeug's default
    HTML error responses.
    """
    for status_code in API_ERROR_SPEC:
        previous = _existing_handler(app, status_code)

        def _make_handler(code: int, prev: Callable[[Any], Any] | None) -> Callable[[Any], Any]:
            def _handle_error(exc: Exception) -> Any:
                if _is_api_request():
                    return _build_api_error_response(code, exc)
                if prev is not None:
                    return prev(exc)
                if isinstance(exc, HTTPException):
                    return exc.get_response(request.environ)
                logger.exception("unhandled error (path=%s): %s", request.path, exc)
                return InternalServerError().get_response(request.environ)

            _handle_error.__name__ = f"api_error_handler_{code}"
            setattr(_handle_error, "_is_api_error_handler", True)
            setattr(_handle_error, "_previous_handler", prev)
            return _handle_error

        app.register_error_handler(status_code, _make_handler(status_code, previous))
