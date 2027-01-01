"""Stdlib-only PII and secret log-redaction engine."""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Pattern

REDACTED: str = "[REDACTED]"

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "private_key",
    }
)

# URL credentials: scheme://user:pass@host or scheme://:pass@host
_URL_CREDENTIALS_RE: Pattern[str] = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^/\s@]+:[^/\s@]*|:[^/\s@]+)(@)"
)

# Bearer tokens: "Authorization: Bearer <token>" or "Bearer <token>"
_BEARER_TOKEN_RE: Pattern[str] = re.compile(
    r"(?i)\b(Bearer\s+)(?!\[REDACTED\])([A-Za-z0-9._~+/=-]+)"
)

# Basic auth tokens: "Authorization: Basic <token>" or "Basic <token>"
_BASIC_AUTH_RE: Pattern[str] = re.compile(
    r"(?i)\b(Authorization\s*[:=]\s*Basic\s+)(?!\[REDACTED\])([A-Za-z0-9+/=]+)"
)

# JSON Web Tokens (3 base64url segments, header & payload starting with eyJ)
_JWT_RE: Pattern[str] = re.compile(
    r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"
)

# Key-value secrets (query params, headers, logfmt, JSON snippets, env assignments)
_KV_SECRET_RE: Pattern[str] = re.compile(
    r"(?i)"
    r"(?P<prefix>(?:^|[\s,{(\[&;?]))"
    r"(?P<key>[\"']?(?:[a-z0-9_-]+[-_])?"
    r"(?:api[-_]?key|apikey|password|passwd|pwd|secret(?:[-_]?key)?|"
    r"token|private[-_]?key|cookie|authorization)[\"']?\s*[:=]\s*)"
    r"(?!(?:Bearer|Basic)\s+\[REDACTED\]|[\"']?\[REDACTED\][\"']?)"
    r"(?:(?P<quote>[\"'])(?P<qval>.*?)(?P=quote)|(?P<uval>[^\s,;\"'&)}\]]+))"
)

# Email addresses
_EMAIL_RE: Pattern[str] = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b"
)

# Standard LogRecord attributes so extra structured fields can be identified reliably.
_STANDARD_RECORD_ATTRS: frozenset[str] = (
    frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())
    | {"message", "asctime"}
)

__all__ = [
    "REDACTED",
    "SENSITIVE_KEYS",
    "redact_text",
    "redact_mapping",
    "SecretRedactingFilter",
]


def _replace_kv_secret(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    key = match.group("key")
    quote = match.group("quote")
    if quote:
        return f"{prefix}{key}{quote}{REDACTED}{quote}"
    return f"{prefix}{key}{REDACTED}"


def _is_sensitive_key(key: Any) -> bool:
    """Return True if a mapping key or attribute name indicates a sensitive field."""
    normalized = str(key).strip().lower().replace("-", "_")
    if not normalized:
        return False
    if normalized in SENSITIVE_KEYS:
        return True
    return any(sensitive in normalized for sensitive in SENSITIVE_KEYS)


def redact_text(text: str, redact_emails: bool = True) -> str:
    """Scrub URL credentials, Bearer/Basic tokens, JWTs, KV secrets, and emails."""
    if not isinstance(text, str) or not text:
        return text

    result = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}\2", text)
    result = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED}", result)
    result = _BASIC_AUTH_RE.sub(rf"\1{REDACTED}", result)
    result = _JWT_RE.sub(REDACTED, result)
    result = _KV_SECRET_RE.sub(_replace_kv_secret, result)
    if redact_emails:
        result = _EMAIL_RE.sub(REDACTED, result)
    return result


def _redact_value(data: Any, *, redact_emails: bool, seen: set[int]) -> Any:
    if isinstance(data, str):
        return redact_text(data, redact_emails=redact_emails)

    if isinstance(data, Mapping):
        obj_id = id(data)
        if obj_id in seen:
            return REDACTED
        seen.add(obj_id)
        try:
            redacted_dict: dict[Any, Any] = {}
            for key, value in data.items():
                if _is_sensitive_key(key):
                    redacted_dict[key] = REDACTED
                else:
                    redacted_dict[key] = _redact_value(
                        value, redact_emails=redact_emails, seen=seen
                    )
            return redacted_dict
        finally:
            seen.remove(obj_id)

    if isinstance(data, list):
        obj_id = id(data)
        if obj_id in seen:
            return REDACTED
        seen.add(obj_id)
        try:
            return [
                _redact_value(item, redact_emails=redact_emails, seen=seen)
                for item in data
            ]
        finally:
            seen.remove(obj_id)

    if isinstance(data, tuple):
        obj_id = id(data)
        if obj_id in seen:
            return REDACTED
        seen.add(obj_id)
        try:
            return tuple(
                _redact_value(item, redact_emails=redact_emails, seen=seen)
                for item in data
            )
        finally:
            seen.remove(obj_id)

    if isinstance(data, set):
        obj_id = id(data)
        if obj_id in seen:
            return REDACTED
        seen.add(obj_id)
        try:
            return {
                _redact_value(item, redact_emails=redact_emails, seen=seen)
                for item in data
            }
        finally:
            seen.remove(obj_id)

    if isinstance(data, frozenset):
        obj_id = id(data)
        if obj_id in seen:
            return REDACTED
        seen.add(obj_id)
        try:
            return frozenset(
                _redact_value(item, redact_emails=redact_emails, seen=seen)
                for item in data
            )
        finally:
            seen.remove(obj_id)

    return data


def redact_mapping(data: Any, *, redact_emails: bool = True) -> Any:
    """Recursively redact sensitive keys and string values without mutating input."""
    return _redact_value(data, redact_emails=redact_emails, seen=set())


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts secrets and PII from log records before formatting."""

    def __init__(self, name: str = "", *, redact_emails: bool = True) -> None:
        super().__init__(name)
        self.redact_emails = redact_emails

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            redacted_args = redact_mapping(
                record.args, redact_emails=self.redact_emails
            )
            if isinstance(record.msg, str):
                try:
                    formatted = record.msg % redacted_args
                except Exception:
                    record.msg = redact_text(
                        record.msg, redact_emails=self.redact_emails
                    )
                    record.args = redacted_args
                else:
                    record.msg = redact_text(
                        formatted, redact_emails=self.redact_emails
                    )
                    record.args = None
            else:
                record.msg = redact_mapping(
                    record.msg, redact_emails=self.redact_emails
                )
                record.args = redacted_args
        else:
            if isinstance(record.msg, str):
                record.msg = redact_text(
                    record.msg, redact_emails=self.redact_emails
                )
            else:
                record.msg = redact_mapping(
                    record.msg, redact_emails=self.redact_emails
                )

        if isinstance(record.exc_text, str) and record.exc_text:
            record.exc_text = redact_text(
                record.exc_text, redact_emails=self.redact_emails
            )

        for attr, value in list(record.__dict__.items()):
            if attr in _STANDARD_RECORD_ATTRS:
                continue
            if _is_sensitive_key(attr):
                setattr(record, attr, REDACTED)
            else:
                setattr(
                    record,
                    attr,
                    redact_mapping(value, redact_emails=self.redact_emails),
                )

        return True
