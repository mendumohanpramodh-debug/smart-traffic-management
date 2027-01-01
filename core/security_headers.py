"""Strict HTTP security headers, CSP builder, Flask middleware, and compliance auditor.

This module is standalone and has no hard dependency on Flask, PyYAML, or ML weights.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

_NONCE_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_HEADER_UNSAFE_RE = re.compile(r"[\r\n]")
_FORBIDDEN_SCRIPT_TOKENS = frozenset({"unsafe-inline", "unsafe-eval", "*"})

_SAFE_REFERRER_POLICIES = frozenset(
    {
        "no-referrer",
        "same-origin",
        "strict-origin",
        "strict-origin-when-cross-origin",
    }
)
_SAFE_COOP_VALUES = frozenset({"same-origin", "same-origin-allow-popups"})
_SAFE_CORP_VALUES = frozenset({"same-origin", "same-site"})
_MIN_HSTS_MAX_AGE = 31536000  # 1 year in seconds


@dataclass(frozen=True)
class SecurityHeadersConfig:
    """Immutable configuration for HTTP security headers and strict CSP."""

    # Strict Content-Security-Policy directives
    default_src: tuple[str, ...] = ("'self'",)
    script_src: tuple[str, ...] = ("'self'",)
    style_src: tuple[str, ...] = ("'self'",)
    img_src: tuple[str, ...] = ("'self'", "data:", "blob:")
    connect_src: tuple[str, ...] = ("'self'",)
    object_src: tuple[str, ...] = ("'none'",)
    base_uri: tuple[str, ...] = ("'self'",)
    frame_ancestors: tuple[str, ...] = ("'none'",)
    form_action: tuple[str, ...] = ("'self'",)
    upgrade_insecure_requests: bool = False

    # HTTP Strict Transport Security (HSTS)
    https_enabled: bool = False
    hsts_max_age: int = 31536000
    hsts_include_subdomains: bool = True
    hsts_preload: bool = False

    # Standard browser isolation and hardening headers
    x_content_type_options: str = "nosniff"
    x_frame_options: str = "DENY"
    referrer_policy: str = "strict-origin-when-cross-origin"
    cross_origin_opener_policy: str = "same-origin"
    cross_origin_resource_policy: str = "same-origin"
    permissions_policy: str = (
        "geolocation=(), microphone=(), camera=(), payment=(), usb=()"
    )


def generate_csp_nonce(nbytes: int = 16) -> str:
    """Return a cryptographically secure URL-safe nonce suitable for CSP."""
    if nbytes < 16:
        raise ValueError("CSP nonce must use at least 16 random bytes (128 bits)")
    return secrets.token_urlsafe(nbytes)


def _normalize_sources(directive: str, sources: str | Iterable[str]) -> list[str]:
    if isinstance(sources, str):
        raw_tokens = sources.split()
    else:
        raw_tokens = []
        for item in sources:
            raw_tokens.extend(str(item).split())

    cleaned: list[str] = []
    for token in raw_tokens:
        if _HEADER_UNSAFE_RE.search(token) or ";" in token:
            raise ValueError(
                f"CSP directive {directive!r} contains forbidden control characters or ';': {token!r}"
            )
        if token:
            cleaned.append(token)
    return cleaned


def _validate_header_value(name: str, value: str) -> str:
    if _HEADER_UNSAFE_RE.search(value):
        raise ValueError(f"Header {name!r} contains forbidden CR/LF characters")
    return value


def _validate_nonce(nonce: str) -> str:
    if not isinstance(nonce, str) or not nonce or not _NONCE_RE.fullmatch(nonce):
        raise ValueError(
            "CSP nonce must be a non-empty string containing only base64/URL-safe characters"
        )
    return nonce


def build_csp_header(
    config: SecurityHeadersConfig | None = None,
    *,
    nonce: str | None = None,
) -> str:
    """Build a strict Content-Security-Policy header string.

    Enforces that ``script-src`` never contains ``'unsafe-inline'``, ``'unsafe-eval'``,
    or wildcard ``*``. When ``nonce`` is supplied, ``'nonce-<nonce>'`` is appended
    to ``script-src``.
    """
    cfg = config or SecurityHeadersConfig()

    script_tokens = _normalize_sources("script-src", cfg.script_src)
    if not script_tokens:
        raise ValueError("CSP directive 'script-src' must not be empty")

    for token in script_tokens:
        normalized = token.strip("'\"").lower()
        if normalized in _FORBIDDEN_SCRIPT_TOKENS:
            raise ValueError(
                f"Unsafe token {token!r} is forbidden in strict 'script-src' directive"
            )

    if nonce is not None:
        validated_nonce = _validate_nonce(nonce)
        nonce_token = f"'nonce-{validated_nonce}'"
        if nonce_token not in script_tokens:
            script_tokens.append(nonce_token)

    directive_pairs: list[tuple[str, list[str]]] = [
        ("default-src", _normalize_sources("default-src", cfg.default_src)),
        ("script-src", script_tokens),
        ("style-src", _normalize_sources("style-src", cfg.style_src)),
        ("img-src", _normalize_sources("img-src", cfg.img_src)),
        ("connect-src", _normalize_sources("connect-src", cfg.connect_src)),
        ("object-src", _normalize_sources("object-src", cfg.object_src)),
        ("base-uri", _normalize_sources("base-uri", cfg.base_uri)),
        ("frame-ancestors", _normalize_sources("frame-ancestors", cfg.frame_ancestors)),
        ("form-action", _normalize_sources("form-action", cfg.form_action)),
    ]

    parts: list[str] = []
    for name, tokens in directive_pairs:
        if tokens:
            parts.append(f"{name} {' '.join(tokens)}")

    if cfg.upgrade_insecure_requests:
        parts.append("upgrade-insecure-requests")

    return "; ".join(parts)


def build_hsts_header(config: SecurityHeadersConfig) -> str:
    """Build a Strict-Transport-Security header value from config."""
    if config.hsts_max_age < 0:
        raise ValueError("hsts_max_age must be a non-negative integer")
    parts = [f"max-age={config.hsts_max_age}"]
    if config.hsts_include_subdomains:
        parts.append("includeSubDomains")
    if config.hsts_preload:
        parts.append("preload")
    return "; ".join(parts)


def build_security_headers(
    config: SecurityHeadersConfig | None = None,
    *,
    nonce: str | None = None,
) -> dict[str, str]:
    """Return a dictionary of strict HTTP security headers."""
    cfg = config or SecurityHeadersConfig()
    headers: dict[str, str] = {
        "Content-Security-Policy": build_csp_header(cfg, nonce=nonce),
    }

    optional_headers = (
        ("X-Content-Type-Options", cfg.x_content_type_options),
        ("X-Frame-Options", cfg.x_frame_options),
        ("Referrer-Policy", cfg.referrer_policy),
        ("Cross-Origin-Opener-Policy", cfg.cross_origin_opener_policy),
        ("Cross-Origin-Resource-Policy", cfg.cross_origin_resource_policy),
        ("Permissions-Policy", cfg.permissions_policy),
    )
    for header_name, header_value in optional_headers:
        if header_value:
            headers[header_name] = _validate_header_value(header_name, header_value)

    if cfg.https_enabled:
        headers["Strict-Transport-Security"] = build_hsts_header(cfg)

    return headers


def apply_security_headers(
    app: Any,
    config: SecurityHeadersConfig | None = None,
    *,
    overwrite: bool = False,
    nonce_getter: Callable[[], str | None] | None = None,
) -> Any:
    """Register a Flask ``after_request`` hook that applies strict security headers.

    Existing response headers are preserved unless ``overwrite=True``.
    Configuration is validated eagerly at registration time.
    """
    cfg = config or SecurityHeadersConfig()
    # Eagerly validate configuration so misconfigurations fail at startup.
    static_headers = build_security_headers(cfg)

    @app.after_request
    def _attach_security_headers(response: Any) -> Any:
        nonce = nonce_getter() if nonce_getter is not None else None
        headers = (
            build_security_headers(cfg, nonce=nonce)
            if nonce is not None
            else static_headers
        )
        for name, value in headers.items():
            if overwrite or name not in response.headers:
                response.headers[name] = value
        return response

    return app


def _parse_csp(csp_value: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_part in csp_value.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        name = tokens[0].lower()
        # Per CSP spec, duplicate directives are ignored after the first occurrence.
        if name not in directives:
            directives[name] = tokens[1:]
    return directives


def _audit_csp(csp_value: str) -> list[str]:
    warnings: list[str] = []
    directives = _parse_csp(csp_value)
    if not directives:
        return ["Content-Security-Policy header is empty"]

    if "default-src" not in directives:
        warnings.append("CSP is missing 'default-src' directive")
    elif "*" in directives["default-src"]:
        warnings.append("CSP 'default-src' must not contain wildcard '*'")

    script_sources = directives.get("script-src")
    if script_sources is None:
        warnings.append("CSP is missing explicit 'script-src' directive")
        effective_script = directives.get("default-src", [])
    else:
        effective_script = script_sources

    for token in effective_script:
        normalized = token.strip("'\"").lower()
        if normalized in _FORBIDDEN_SCRIPT_TOKENS:
            warnings.append(
                f"CSP 'script-src' contains unsafe source {token!r}"
            )

    style_sources = directives.get("style-src", [])
    for token in style_sources:
        if token.strip("'\"").lower() == "unsafe-inline":
            warnings.append("CSP 'style-src' contains 'unsafe-inline'")

    object_sources = directives.get("object-src")
    if object_sources is None:
        warnings.append("CSP is missing 'object-src' directive")
    elif [t.strip("'\"").lower() for t in object_sources] != ["none"]:
        warnings.append("CSP 'object-src' should be set to 'none'")

    if "base-uri" not in directives:
        warnings.append("CSP is missing 'base-uri' directive")

    if "frame-ancestors" not in directives:
        warnings.append("CSP is missing 'frame-ancestors' directive")

    if "form-action" not in directives:
        warnings.append("CSP is missing 'form-action' directive")

    return warnings


def _audit_hsts(hsts_value: str) -> list[str]:
    warnings: list[str] = []
    directives = [part.strip() for part in hsts_value.split(";") if part.strip()]
    max_age: int | None = None
    has_subdomains = False

    for directive in directives:
        lower = directive.lower()
        if lower.startswith("max-age="):
            raw_age = directive.split("=", 1)[1].strip()
            try:
                max_age = int(raw_age)
            except ValueError:
                warnings.append(f"Strict-Transport-Security has invalid max-age: {raw_age!r}")
        elif lower == "includesubdomains":
            has_subdomains = True

    if max_age is None:
        warnings.append("Strict-Transport-Security is missing 'max-age'")
    elif max_age < _MIN_HSTS_MAX_AGE:
        warnings.append(
            f"Strict-Transport-Security max-age ({max_age}) is below recommended {_MIN_HSTS_MAX_AGE}"
        )

    if not has_subdomains:
        warnings.append("Strict-Transport-Security is missing 'includeSubDomains'")

    return warnings


def audit_response_headers(
    headers: Mapping[str, str],
    *,
    require_hsts: bool = False,
) -> dict[str, Any]:
    """Audit HTTP response headers against strict security and CSP requirements.

    Returns a dictionary:
        {
            "compliant": bool,
            "missing": list[str],
            "warnings": list[str],
            "score": int,  # 0..100
        }
    """
    normalized: dict[str, str] = {}
    for key, value in headers.items():
        normalized[key.lower()] = str(value).strip()

    required_headers = [
        "Content-Security-Policy",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Cross-Origin-Opener-Policy",
        "Cross-Origin-Resource-Policy",
        "Permissions-Policy",
    ]
    if require_hsts:
        required_headers.append("Strict-Transport-Security")

    missing: list[str] = []
    warnings: list[str] = []

    for header_name in required_headers:
        value = normalized.get(header_name.lower(), "")
        if not value:
            missing.append(header_name)

    csp = normalized.get("content-security-policy", "")
    if csp:
        warnings.extend(_audit_csp(csp))

    xcto = normalized.get("x-content-type-options", "")
    if xcto and xcto.lower() != "nosniff":
        warnings.append(f"X-Content-Type-Options should be 'nosniff', got {xcto!r}")

    xfo = normalized.get("x-frame-options", "")
    if xfo and xfo.upper() not in {"DENY", "SAMEORIGIN"}:
        warnings.append(f"X-Frame-Options should be 'DENY' or 'SAMEORIGIN', got {xfo!r}")

    rp = normalized.get("referrer-policy", "")
    if rp and rp.lower() not in _SAFE_REFERRER_POLICIES:
        warnings.append(f"Referrer-Policy {rp!r} is weaker than recommended strict policies")

    coop = normalized.get("cross-origin-opener-policy", "")
    if coop and coop.lower() not in _SAFE_COOP_VALUES:
        warnings.append(f"Cross-Origin-Opener-Policy should be 'same-origin', got {coop!r}")

    corp = normalized.get("cross-origin-resource-policy", "")
    if corp and corp.lower() not in _SAFE_CORP_VALUES:
        warnings.append(f"Cross-Origin-Resource-Policy should be 'same-origin', got {corp!r}")

    hsts = normalized.get("strict-transport-security", "")
    if hsts:
        warnings.extend(_audit_hsts(hsts))

    # Compute compliance score in [0, 100].
    if len(missing) == len(required_headers):
        score = 0
    else:
        missing_penalty = round((len(missing) / len(required_headers)) * 100)
        warning_penalty = len(warnings) * 10
        score = max(0, min(100, 100 - missing_penalty - warning_penalty))

    return {
        "compliant": len(missing) == 0 and len(warnings) == 0,
        "missing": missing,
        "warnings": warnings,
        "score": score,
    }
