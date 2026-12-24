"""Unit and standalone Flask tests for core.security_headers."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest
from flask import Flask, Response, g

from core.security_headers import (
    SecurityHeadersConfig,
    apply_security_headers,
    audit_response_headers,
    build_csp_header,
    build_hsts_header,
    build_security_headers,
    generate_csp_nonce,
)


def test_config_is_frozen_and_has_strict_defaults():
    cfg = SecurityHeadersConfig()
    assert cfg.default_src == ("'self'",)
    assert cfg.script_src == ("'self'",)
    assert cfg.style_src == ("'self'",)
    assert cfg.img_src == ("'self'", "data:", "blob:")
    assert cfg.connect_src == ("'self'",)
    assert cfg.object_src == ("'none'",)
    assert cfg.base_uri == ("'self'",)
    assert cfg.frame_ancestors == ("'none'",)
    assert cfg.form_action == ("'self'",)
    assert cfg.https_enabled is False
    assert cfg.hsts_max_age == 31536000
    assert cfg.hsts_include_subdomains is True
    assert cfg.hsts_preload is False
    assert cfg.x_content_type_options == "nosniff"
    assert cfg.x_frame_options == "DENY"
    assert cfg.referrer_policy == "strict-origin-when-cross-origin"
    assert cfg.cross_origin_opener_policy == "same-origin"
    assert cfg.cross_origin_resource_policy == "same-origin"
    assert cfg.permissions_policy

    with pytest.raises(FrozenInstanceError):
        cfg.https_enabled = True  # type: ignore[misc]


def test_build_csp_header_without_and_with_nonce():
    cfg = SecurityHeadersConfig()
    csp = build_csp_header(cfg)
    assert csp == (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )

    nonce = generate_csp_nonce()
    csp_with_nonce = build_csp_header(cfg, nonce=nonce)
    assert f"script-src 'self' 'nonce-{nonce}'" in csp_with_nonce
    assert "'unsafe-inline'" not in csp_with_nonce
    assert "'unsafe-eval'" not in csp_with_nonce


@pytest.mark.parametrize(
    "unsafe_script_src",
    [
        ("'self'", "'unsafe-inline'"),
        ("'self'", "'unsafe-eval'"),
        ("'self'", "*"),
        ("unsafe-inline",),
        ("'UNSAFE-EVAL'",),
        ("*",),
        (),
    ],
)
def test_build_csp_header_rejects_unsafe_script_src(unsafe_script_src):
    cfg = SecurityHeadersConfig(script_src=unsafe_script_src)
    with pytest.raises(ValueError):
        build_csp_header(cfg)


@pytest.mark.parametrize("bad_nonce", ["", "bad nonce", "abc;script-src *", "abc\r\nX-Evil: 1", "a'b"])
def test_build_csp_header_rejects_invalid_nonce(bad_nonce):
    with pytest.raises(ValueError):
        build_csp_header(SecurityHeadersConfig(), nonce=bad_nonce)


def test_build_csp_header_rejects_header_injection_in_directives():
    cfg = SecurityHeadersConfig(connect_src=("'self'", "https://api.example.com;\r\nX-Injected: 1"))
    with pytest.raises(ValueError):
        build_csp_header(cfg)


def test_build_security_headers_hsts_toggle_and_options():
    http_headers = build_security_headers(SecurityHeadersConfig(https_enabled=False))
    assert "Strict-Transport-Security" not in http_headers
    assert http_headers["X-Content-Type-Options"] == "nosniff"
    assert http_headers["X-Frame-Options"] == "DENY"
    assert http_headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert http_headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert http_headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "Permissions-Policy" in http_headers
    assert "Content-Security-Policy" in http_headers

    https_headers = build_security_headers(
        SecurityHeadersConfig(https_enabled=True, hsts_max_age=31536000, hsts_include_subdomains=True, hsts_preload=False)
    )
    assert https_headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"

    preload_headers = build_security_headers(
        SecurityHeadersConfig(https_enabled=True, hsts_max_age=63072000, hsts_include_subdomains=True, hsts_preload=True)
    )
    assert preload_headers["Strict-Transport-Security"] == "max-age=63072000; includeSubDomains; preload"

    with pytest.raises(ValueError):
        build_hsts_header(SecurityHeadersConfig(https_enabled=True, hsts_max_age=-1))


def test_apply_security_headers_flask_middleware_preserves_existing_by_default():
    app = Flask(__name__)

    @app.route("/default")
    def default_route():
        return "ok"

    @app.route("/custom")
    def custom_route():
        resp = Response("ok")
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    apply_security_headers(app, SecurityHeadersConfig(https_enabled=True))
    client = app.test_client()

    resp_default = client.get("/default")
    assert resp_default.status_code == 200
    assert resp_default.headers["X-Frame-Options"] == "DENY"
    assert resp_default.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert resp_default.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"

    audit = audit_response_headers(resp_default.headers, require_hsts=True)
    assert audit == {"compliant": True, "missing": [], "warnings": [], "score": 100}

    # Existing route-level header is preserved when overwrite=False
    resp_custom = client.get("/custom")
    assert resp_custom.headers["Referrer-Policy"] == "no-referrer"
    assert resp_custom.headers["X-Content-Type-Options"] == "nosniff"


def test_apply_security_headers_flask_middleware_overwrite_and_dynamic_nonce():
    app = Flask(__name__)

    @app.before_request
    def _set_nonce():
        g.csp_nonce = generate_csp_nonce()

    @app.route("/override")
    def override_route():
        resp = Response("ok")
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        return resp

    apply_security_headers(
        app,
        SecurityHeadersConfig(),
        overwrite=True,
        nonce_getter=lambda: getattr(g, "csp_nonce", None),
    )
    client = app.test_client()

    resp_a = client.get("/override")
    resp_b = client.get("/override")

    assert resp_a.headers["X-Frame-Options"] == "DENY"
    assert "'nonce-" in resp_a.headers["Content-Security-Policy"]
    assert resp_a.headers["Content-Security-Policy"] != resp_b.headers["Content-Security-Policy"]

    audit = audit_response_headers(resp_a.headers, require_hsts=False)
    assert audit["compliant"] is True
    assert audit["score"] == 100


def test_apply_security_headers_fails_fast_on_unsafe_config():
    app = Flask(__name__)
    unsafe_cfg = SecurityHeadersConfig(script_src=("'self'", "'unsafe-inline'"))
    with pytest.raises(ValueError):
        apply_security_headers(app, unsafe_cfg)


def test_audit_response_headers_pass_cases():
    headers = build_security_headers(SecurityHeadersConfig())
    result = audit_response_headers(headers, require_hsts=False)
    assert result["compliant"] is True
    assert result["missing"] == []
    assert result["warnings"] == []
    assert result["score"] == 100

    # Case-insensitive keys are accepted
    lower_headers = {k.lower(): v for k, v in headers.items()}
    lower_result = audit_response_headers(lower_headers, require_hsts=False)
    assert lower_result["compliant"] is True
    assert lower_result["score"] == 100


def test_audit_response_headers_fail_cases():
    # Empty headers
    empty_audit = audit_response_headers({}, require_hsts=False)
    assert empty_audit["compliant"] is False
    assert empty_audit["score"] == 0
    assert "Content-Security-Policy" in empty_audit["missing"]
    assert "X-Frame-Options" in empty_audit["missing"]

    # Missing HSTS when require_hsts=True
    http_headers = build_security_headers(SecurityHeadersConfig(https_enabled=False))
    hsts_audit = audit_response_headers(http_headers, require_hsts=True)
    assert hsts_audit["compliant"] is False
    assert hsts_audit["missing"] == ["Strict-Transport-Security"]
    assert 0 < hsts_audit["score"] < 100

    # Weak HSTS max-age and missing includeSubDomains
    weak_hsts_headers = dict(http_headers)
    weak_hsts_headers["Strict-Transport-Security"] = "max-age=60"
    weak_hsts_audit = audit_response_headers(weak_hsts_headers, require_hsts=True)
    assert weak_hsts_audit["compliant"] is False
    assert weak_hsts_audit["missing"] == []
    assert any("max-age" in w for w in weak_hsts_audit["warnings"])
    assert any("includeSubDomains" in w for w in weak_hsts_audit["warnings"])

    # Unsafe CSP script-src tokens
    unsafe_csp_headers = dict(http_headers)
    unsafe_csp_headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' *; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    )
    csp_audit = audit_response_headers(unsafe_csp_headers, require_hsts=False)
    assert csp_audit["compliant"] is False
    assert len(csp_audit["warnings"]) >= 3
    assert csp_audit["score"] < 100

    # Weak non-CSP headers
    weak_headers = dict(http_headers)
    weak_headers["X-Content-Type-Options"] = "invalid"
    weak_headers["X-Frame-Options"] = "ALLOWALL"
    weak_headers["Referrer-Policy"] = "unsafe-url"
    weak_headers["Cross-Origin-Opener-Policy"] = "unsafe-none"
    weak_headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    weak_audit = audit_response_headers(weak_headers, require_hsts=False)
    assert weak_audit["compliant"] is False
    assert len(weak_audit["warnings"]) == 5
    assert weak_audit["score"] < 100
