"""Tests for standardized JSON API error handlers."""

from __future__ import annotations

import pytest
from flask import abort, request

from dashboard.error_handlers import register_api_error_handlers


def _assert_api_error_envelope(
    response,
    *,
    expected_status: int,
    expected_error: str,
    expected_path: str,
) -> dict:
    assert response.status_code == expected_status
    assert response.mimetype == "application/json"
    assert response.headers.get("Cache-Control") == "no-store"

    data = response.get_json()
    assert isinstance(data, dict)
    assert set(data.keys()) == {"error", "message", "status", "path", "request_id"}
    assert data["error"] == expected_error
    assert isinstance(data["message"], str) and data["message"].strip()
    assert data["status"] == expected_status
    assert data["path"] == expected_path
    assert isinstance(data["request_id"], str) and len(data["request_id"]) > 0
    assert response.headers.get("X-Request-ID") == data["request_id"]
    return data


def test_api_404_returns_standardized_json(client):
    resp = client.get("/api/does-not-exist")
    _assert_api_error_envelope(
        resp,
        expected_status=404,
        expected_error="not_found",
        expected_path="/api/does-not-exist",
    )


def test_non_api_404_preserves_html_error_page(client):
    resp = client.get("/does-not-exist-browser-page")
    assert resp.status_code == 404
    assert resp.mimetype == "text/html"
    body = resp.get_data(as_text=True)
    assert "Page not found." in body
    assert "<html" in body.lower()


def test_api_405_returns_standardized_json(client):
    resp = client.delete("/api/override")
    _assert_api_error_envelope(
        resp,
        expected_status=405,
        expected_error="method_not_allowed",
        expected_path="/api/override",
    )
    assert "POST" in resp.headers.get("Allow", "")


def test_non_api_405_preserves_html_response(client):
    resp = client.delete("/login")
    assert resp.status_code == 405
    assert resp.mimetype == "text/html"
    assert "<html" in resp.get_data(as_text=True).lower() or "method not allowed" in resp.get_data(as_text=True).lower()


def test_api_400_returns_standardized_json_and_non_api_renders_html(app):
    @app.route("/api/_test/bad-request", methods=["POST"])
    def _api_bad_request():
        # Force Werkzeug BadRequest via non-silent JSON parsing or explicit abort
        request.get_json(force=True)
        abort(400, description="Invalid request parameter.")

    @app.route("/_test/bad-request-page")
    def _page_bad_request():
        abort(400)

    test_client = app.test_client()

    api_resp = test_client.post(
        "/api/_test/bad-request",
        data="{not-valid-json",
        content_type="application/json",
    )
    _assert_api_error_envelope(
        api_resp,
        expected_status=400,
        expected_error="bad_request",
        expected_path="/api/_test/bad-request",
    )

    abort_resp = test_client.post("/api/_test/bad-request", json={"ok": True})
    abort_data = _assert_api_error_envelope(
        abort_resp,
        expected_status=400,
        expected_error="bad_request",
        expected_path="/api/_test/bad-request",
    )
    assert abort_data["message"] == "Invalid request parameter."

    page_resp = test_client.get("/_test/bad-request-page")
    assert page_resp.status_code == 400
    assert page_resp.mimetype == "text/html"


def test_api_413_returns_standardized_json(app):
    app.config["MAX_CONTENT_LENGTH"] = 32

    @app.route("/api/_test/large-upload", methods=["POST"])
    def _api_large():
        _ = request.get_data()
        return {"ok": True}

    test_client = app.test_client()
    resp = test_client.post(
        "/api/_test/large-upload",
        data=b"x" * 1024,
        content_type="application/octet-stream",
    )
    _assert_api_error_envelope(
        resp,
        expected_status=413,
        expected_error="payload_too_large",
        expected_path="/api/_test/large-upload",
    )


def test_api_500_returns_standardized_json_without_leaking_internals(app):
    secret_detail = "SUPER_SECRET_DB_PASSWORD_99182 /srv/internal/secrets.py"

    @app.route("/api/_test/crash")
    def _api_crash():
        raise RuntimeError(secret_detail)

    @app.route("/api/_test/abort500")
    def _api_abort500():
        abort(500, description=secret_detail)

    # Disable exception propagation so Flask routes unhandled exceptions to the 500 handler.
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    test_client = app.test_client()

    for path in ("/api/_test/crash", "/api/_test/abort500"):
        resp = test_client.get(path)
        data = _assert_api_error_envelope(
            resp,
            expected_status=500,
            expected_error="internal_server_error",
            expected_path=path,
        )
        raw_body = resp.get_data(as_text=True)
        assert secret_detail not in raw_body
        assert "RuntimeError" not in raw_body
        assert "Traceback" not in raw_body
        assert data["message"] == "An internal server error occurred."


@pytest.mark.parametrize(
    ("status_code", "expected_error"),
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (429, "too_many_requests"),
    ],
)
def test_api_additional_http_error_codes_return_standardized_json(app, status_code, expected_error):
    path = f"/api/_test/code-{status_code}"

    @app.route(path, endpoint=f"test_code_{status_code}")
    def _trigger(code=status_code):
        abort(code)

    test_client = app.test_client()
    resp = test_client.get(path)
    _assert_api_error_envelope(
        resp,
        expected_status=status_code,
        expected_error=expected_error,
        expected_path=path,
    )


def test_non_api_403_preserves_html_error_page(app):
    @app.route("/_test/forbidden-page")
    def _forbidden_page():
        abort(403)

    resp = app.test_client().get("/_test/forbidden-page")
    assert resp.status_code == 403
    assert resp.mimetype == "text/html"
    assert "permission" in resp.get_data(as_text=True).lower()


def test_request_id_header_propagation_and_sanitization(client):
    valid_resp = client.get("/api/missing", headers={"X-Request-ID": "req-abc_123.45"})
    data = _assert_api_error_envelope(
        valid_resp,
        expected_status=404,
        expected_error="not_found",
        expected_path="/api/missing",
    )
    assert data["request_id"] == "req-abc_123.45"

    # Unsafe/invalid X-Request-ID values must be ignored and replaced with a generated ID.
    unsafe_resp = client.get("/api/missing", headers={"X-Request-ID": "bad id with spaces; <script>"})
    unsafe_data = _assert_api_error_envelope(
        unsafe_resp,
        expected_status=404,
        expected_error="not_found",
        expected_path="/api/missing",
    )
    assert "<script>" not in unsafe_data["request_id"]
    assert " " not in unsafe_data["request_id"]


def test_register_api_error_handlers_is_idempotent(app):
    register_api_error_handlers(app)
    test_client = app.test_client()

    api_resp = test_client.get("/api/still-missing")
    _assert_api_error_envelope(
        api_resp,
        expected_status=404,
        expected_error="not_found",
        expected_path="/api/still-missing",
    )

    page_resp = test_client.get("/still-missing-page")
    assert page_resp.status_code == 404
    assert page_resp.mimetype == "text/html"
