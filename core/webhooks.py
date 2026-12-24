"""Standalone, stdlib-only HMAC-SHA256 signed webhook dispatcher.

Provides:
- SSRF-safe webhook URL validation (`validate_webhook_url`, `WebhookEndpoint`)
- HMAC-SHA256 payload signing and constant-time verification (`sign_payload`, `verify_signature`)
- Exponential-backoff retry delivery (`WebhookDispatcher`, `WebhookDeliveryResult`)
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

__all__ = [
    "WebhookDeliveryResult",
    "WebhookDispatcher",
    "WebhookEndpoint",
    "sign_payload",
    "validate_webhook_url",
    "verify_signature",
]

TransportFn = Callable[[str, Mapping[str, str], bytes, float], tuple[int, str]]
SleepFn = Callable[[float], None]

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_RETRYABLE_STATUS_CODES = frozenset({429})


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address is private, loopback, link-local, or non-global."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        if _is_disallowed_ip(addr.ipv4_mapped):
            return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    )


def validate_webhook_url(url: str, *, allow_private_urls: bool = False) -> str:
    """Validate a webhook target URL against scheme, credential, and SSRF rules.

    Raises:
        ValueError: If the URL is malformed, uses a disallowed scheme, embeds
            credentials, or targets a private/loopback/link-local address when
            ``allow_private_urls`` is False.
    """
    if not isinstance(url, str) or not url:
        raise ValueError("Webhook URL must be a non-empty string.")
    if url != url.strip() or any(ch in url for ch in ("\r", "\n")):
        raise ValueError("Webhook URL must not contain leading/trailing whitespace or newlines.")

    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"Unsupported webhook URL scheme {parsed.scheme!r}; only http and https are allowed.")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Webhook URL must not contain embedded credentials.")

    # Accessing parsed.port validates that an explicit port is a valid integer in 0..65535.
    _ = parsed.port

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Webhook URL must include a valid hostname.")

    if not allow_private_urls:
        normalized_host = hostname.rstrip(".").lower()
        if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
            raise ValueError(f"Webhook URL host {hostname!r} is a loopback/localhost address.")

        # Strip optional IPv6 zone identifier (e.g., fe80::1%eth0 or fe80::1%25eth0).
        ip_candidate = normalized_host.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_candidate)
        except ValueError:
            ip_obj = None

        if ip_obj is not None and _is_disallowed_ip(ip_obj):
            raise ValueError(f"Webhook URL host {hostname!r} is a private or non-global IP address.")

    return url


@dataclass(frozen=True)
class WebhookEndpoint:
    """Immutable configuration for a single webhook subscriber."""

    endpoint_id: str
    url: str
    secret: str
    events: tuple[str, ...] = ()
    timeout_s: float = 5.0
    max_retries: int = 3
    enabled: bool = True
    allow_private_urls: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.endpoint_id, str) or not self.endpoint_id.strip():
            raise ValueError("endpoint_id must be a non-empty string.")
        if not isinstance(self.secret, str) or not self.secret:
            raise ValueError("secret must be a non-empty string.")
        if isinstance(self.timeout_s, bool) or self.timeout_s <= 0 or not math.isfinite(self.timeout_s):
            raise ValueError("timeout_s must be a positive finite number.")
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer.")

        validate_webhook_url(self.url, allow_private_urls=self.allow_private_urls)

        if not isinstance(self.events, tuple):
            object.__setattr__(self, "events", tuple(self.events))

    def subscribes_to(self, event_type: str) -> bool:
        """Return True if this endpoint subscribes to ``event_type`` (exact or wildcard)."""
        return "*" in self.events or event_type in self.events


@dataclass
class WebhookDeliveryResult:
    """Outcome of dispatching a single event to a single webhook endpoint."""

    endpoint_id: str
    event_type: str
    delivered: bool
    status_code: int | None
    attempts: int
    duration_ms: float
    error: str | None = None
    delivery_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this result."""
        return {
            "endpoint_id": self.endpoint_id,
            "event_type": self.event_type,
            "delivered": self.delivered,
            "status_code": self.status_code,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "delivery_id": self.delivery_id,
        }


def sign_payload(secret: str | bytes, timestamp: int | str, body_bytes: bytes) -> str:
    """Compute ``v1=<hmac-sha256-hex>`` over ``f"{timestamp}.".encode() + body_bytes``."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    message = f"{timestamp}.".encode("utf-8") + bytes(body_bytes)
    digest = hmac.new(secret_bytes, message, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_signature(
    secret: str | bytes,
    timestamp: int | str,
    body_bytes: bytes,
    signature: str,
    *,
    max_skew_s: int | float | None = 300,
    now: float | None = None,
) -> bool:
    """Verify an HMAC-SHA256 webhook signature and optional replay timestamp skew."""
    if not isinstance(signature, str) or not signature.startswith("v1="):
        return False
    if isinstance(timestamp, bool):
        return False

    try:
        ts_val = int(timestamp) if isinstance(timestamp, (int, str)) else float(timestamp)
    except (TypeError, ValueError):
        return False

    if not math.isfinite(ts_val):
        return False

    if max_skew_s is not None:
        if isinstance(max_skew_s, bool) or max_skew_s < 0:
            return False
        current_time = time.time() if now is None else now
        if abs(current_time - ts_val) > max_skew_s:
            return False

    expected = sign_payload(secret, timestamp, body_bytes)
    return hmac.compare_digest(expected, signature)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable HTTP redirects to prevent redirect-based SSRF bypasses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _default_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_s: float,
) -> tuple[int, str]:
    """Send an HTTP POST request using stdlib ``urllib.request`` without following redirects."""
    opener = urllib.request.build_opener(_NoRedirectHandler)
    request = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method="POST",
    )
    try:
        with opener.open(request, timeout=timeout_s) as response:
            status = int(response.status)
            response_text = response.read().decode("utf-8", errors="replace")
            return status, response_text
    except urllib.error.HTTPError as exc:
        response_text = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        return int(exc.code), response_text


def _is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS_CODES or 500 <= status_code < 600


class WebhookDispatcher:
    """Dispatches signed JSON webhook events with exponential-backoff retries."""

    def __init__(
        self,
        endpoints: Iterable[WebhookEndpoint] = (),
        *,
        transport: TransportFn | None = None,
        sleep_fn: SleepFn | None = None,
        base_backoff_s: float = 0.5,
        max_backoff_s: float = 10.0,
    ) -> None:
        if base_backoff_s < 0 or not math.isfinite(base_backoff_s):
            raise ValueError("base_backoff_s must be a non-negative finite number.")
        if max_backoff_s < 0 or not math.isfinite(max_backoff_s):
            raise ValueError("max_backoff_s must be a non-negative finite number.")

        self.endpoints: tuple[WebhookEndpoint, ...] = tuple(endpoints)
        self._transport: TransportFn = _default_transport if transport is None else transport
        self._sleep_fn: SleepFn = time.sleep if sleep_fn is None else sleep_fn
        self.base_backoff_s = float(base_backoff_s)
        self.max_backoff_s = float(max_backoff_s)

    def _backoff_delay(self, attempt: int) -> float:
        return min(self.max_backoff_s, self.base_backoff_s * (2 ** (attempt - 1)))

    def _deliver_one(
        self,
        endpoint: WebhookEndpoint,
        event_type: str,
        body_bytes: bytes,
        delivery_id: str,
        timestamp: int,
    ) -> WebhookDeliveryResult:
        signature = sign_payload(endpoint.secret, timestamp, body_bytes)
        headers = {
            "Content-Type": "application/json",
            "X-Traffic-Event": event_type,
            "X-Traffic-Delivery-ID": delivery_id,
            "X-Traffic-Timestamp": str(timestamp),
            "X-Traffic-Signature": signature,
        }

        max_attempts = endpoint.max_retries + 1
        started = time.monotonic()
        last_status: int | None = None
        last_error: str | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                status_code, response_text = self._transport(
                    endpoint.url,
                    headers,
                    body_bytes,
                    endpoint.timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 - treat transport failures as retryable network errors
                last_status = None
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < max_attempts:
                    self._sleep_fn(self._backoff_delay(attempt))
                    continue
                return WebhookDeliveryResult(
                    endpoint_id=endpoint.endpoint_id,
                    event_type=event_type,
                    delivered=False,
                    status_code=None,
                    attempts=attempt,
                    duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                    error=last_error,
                    delivery_id=delivery_id,
                )

            if 200 <= status_code < 300:
                return WebhookDeliveryResult(
                    endpoint_id=endpoint.endpoint_id,
                    event_type=event_type,
                    delivered=True,
                    status_code=status_code,
                    attempts=attempt,
                    duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                    error=None,
                    delivery_id=delivery_id,
                )

            snippet = response_text.strip()[:200] if response_text else ""
            last_status = status_code
            last_error = f"HTTP {status_code}: {snippet}" if snippet else f"HTTP {status_code}"

            if _is_retryable_status(status_code) and attempt < max_attempts:
                self._sleep_fn(self._backoff_delay(attempt))
                continue

            return WebhookDeliveryResult(
                endpoint_id=endpoint.endpoint_id,
                event_type=event_type,
                delivered=False,
                status_code=last_status,
                attempts=attempt,
                duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                error=last_error,
                delivery_id=delivery_id,
            )

        return WebhookDeliveryResult(
            endpoint_id=endpoint.endpoint_id,
            event_type=event_type,
            delivered=False,
            status_code=last_status,
            attempts=max_attempts,
            duration_ms=round((time.monotonic() - started) * 1000.0, 3),
            error=last_error,
            delivery_id=delivery_id,
        )

    def dispatch(
        self,
        event_type: str,
        payload: Any,
        *,
        delivery_id: str | None = None,
        now: float | None = None,
    ) -> list[WebhookDeliveryResult]:
        """Dispatch ``event_type`` with ``payload`` to all matching enabled endpoints."""
        resolved_delivery_id = str(uuid.uuid4()) if delivery_id is None else delivery_id
        timestamp = int(time.time() if now is None else now)

        if isinstance(payload, bytes):
            body_bytes = payload
        else:
            body_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")

        results: list[WebhookDeliveryResult] = []
        for endpoint in self.endpoints:
            if not endpoint.enabled or not endpoint.subscribes_to(event_type):
                continue
            results.append(
                self._deliver_one(
                    endpoint=endpoint,
                    event_type=event_type,
                    body_bytes=body_bytes,
                    delivery_id=resolved_delivery_id,
                    timestamp=timestamp,
                )
            )
        return results
