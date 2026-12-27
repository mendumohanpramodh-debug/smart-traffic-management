"""Non-blocking outbound webhook alert dispatcher.

Uses only the Python standard library (``urllib.request``, ``hmac``, ``ipaddress``,
``socket``, ``queue``, ``threading``) so runtime dependencies stay unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from core.db import Database, utc_now

logger = logging.getLogger("traffic.alerts")

ALERT_EVENTS: tuple[str, ...] = (
    "emergency_preemption",
    "red_light_violation",
    "footpath_violation",
    "manual_override",
    "camera_disconnect",
)

ALERT_EVENT_LABELS: dict[str, str] = {
    "emergency_preemption": "Emergency preemption",
    "red_light_violation": "Red light violation",
    "footpath_violation": "Footpath violation",
    "manual_override": "Manual override",
    "camera_disconnect": "Camera disconnect",
    "test": "Test alert",
}

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal")


class WebhookURLError(ValueError):
    """Raised when a webhook target URL fails scheme or SSRF validation."""


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    addr = _unwrap_ip(ip)
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_webhook_url(
    url: str,
    *,
    allow_private: bool = False,
    require_dns: bool = False,
    resolver: Callable[..., list] | None = None,
) -> str:
    """Validate a webhook URL against scheme and SSRF rules.

    Blocks non-HTTP(S) schemes and loopback, private, link-local, multicast,
    reserved, or unspecified IP addresses by default.
    """
    if not isinstance(url, str):
        raise WebhookURLError("webhook URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise WebhookURLError("webhook URL is required")
    if len(cleaned) > 2048:
        raise WebhookURLError("webhook URL is too long (max 2048 characters)")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in cleaned):
        raise WebhookURLError(
            "webhook URL must not contain whitespace or control characters"
        )

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise WebhookURLError("webhook URL must use http or https scheme")
    if parsed.username or parsed.password:
        raise WebhookURLError("webhook URL must not include embedded credentials")

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise WebhookURLError("webhook URL must include a hostname")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookURLError("webhook URL has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise WebhookURLError("webhook URL port out of range")

    if allow_private:
        return cleaned

    if hostname in _BLOCKED_HOSTNAMES or any(
        hostname.endswith(sfx) for sfx in _BLOCKED_SUFFIXES
    ):
        raise WebhookURLError(f"webhook host {hostname!r} is not allowed")

    # Check IP literal first.
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise WebhookURLError(
                f"webhook target IP {literal_ip} is blocked by SSRF policy"
            )
        return cleaned

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(
            hostname,
            port or (443 if scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        if require_dns:
            raise WebhookURLError(
                f"could not resolve webhook host {hostname!r}: {exc}"
            ) from exc
        return cleaned

    if not infos and require_dns:
        raise WebhookURLError(f"could not resolve webhook host {hostname!r}")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        # Strip IPv6 zone identifier if present.
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if _is_disallowed_ip(resolved_ip):
            raise WebhookURLError(
                f"webhook host {hostname!r} resolved to blocked IP {resolved_ip}"
            )

    return cleaned


def sign_payload(secret: str, body: bytes) -> str:
    """Compute HMAC-SHA256 signature header value for a webhook payload."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def serialize_webhook_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Return an API-safe representation of a webhook rule with masked secret."""
    has_secret = bool(rule.get("secret"))
    return {
        "id": rule["id"],
        "name": rule["name"],
        "url": rule["url"],
        "events": list(rule.get("events") or []),
        "cooldown_seconds": int(rule.get("cooldown_seconds", 60)),
        "enabled": bool(rule.get("enabled", True)),
        "has_secret": has_secret,
        "secret": "***" if has_secret else "",
        "created_at": rule.get("created_at"),
        "updated_at": rule.get("updated_at"),
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects to prevent SSRF redirect bypasses."""

    def redirect_request(
        self, req, fp, code, msg, headers, newurl
    ):  # pragma: no cover - defensive
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked ({code})", headers, fp
        )


def _default_http_post(
    url: str, body: bytes, headers: dict[str, str], timeout: float
) -> tuple[int, str]:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            return status, ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"HTTP {exc.code}: {exc.reason}"
    except urllib.error.URLError as exc:
        return 0, f"connection error: {exc.reason}"
    except TimeoutError:
        return 0, "request timed out"
    except OSError as exc:
        return 0, f"network error: {exc}"


class AlertDispatcher:
    """Bounded-queue background webhook dispatcher with cooldown and retries."""

    def __init__(
        self,
        db: Database,
        *,
        config: dict[str, Any] | None = None,
        queue_size: int | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        backoff_seconds: float | None = None,
        allow_private_urls: bool | None = None,
        sender: Callable[[str, bytes, dict[str, str], float], tuple[int, str]]
        | None = None,
        resolver: Callable[..., list] | None = None,
    ) -> None:
        alerts_cfg = (
            (config or {}).get("alerts", {}) if isinstance(config, dict) else {}
        )
        self.db = db
        self.queue_size = max(
            1,
            int(
                queue_size
                if queue_size is not None
                else alerts_cfg.get("queue_size", 256)
            ),
        )
        self.timeout_seconds = max(
            0.2,
            float(
                timeout_seconds
                if timeout_seconds is not None
                else alerts_cfg.get("timeout_seconds", 5.0)
            ),
        )
        self.max_retries = max(
            1,
            min(
                int(
                    max_retries
                    if max_retries is not None
                    else alerts_cfg.get("max_retries", 3)
                ),
                5,
            ),
        )
        self.backoff_seconds = max(
            0.0,
            float(
                backoff_seconds
                if backoff_seconds is not None
                else alerts_cfg.get("backoff_seconds", 0.5)
            ),
        )
        self.allow_private_urls = bool(
            allow_private_urls
            if allow_private_urls is not None
            else alerts_cfg.get("allow_private_urls", False)
        )
        self._sender = sender or _default_http_post
        self._resolver = resolver

        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=self.queue_size)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[int, str], float] = {}
        self._dropped_events = 0
        self._delivered_count = 0
        self._failed_count = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="traffic-alert-dispatcher", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            dropped = self._dropped_events
            delivered = self._delivered_count
            failed = self._failed_count
        return {
            "running": bool(
                self._thread and self._thread.is_alive() and not self._stop.is_set()
            ),
            "queued": self._queue.qsize(),
            "queue_size": self.queue_size,
            "dropped_events": dropped,
            "delivered": delivered,
            "failed": failed,
        }

    def emit(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        source: str | None = None,
        dedup_key: str | None = None,
    ) -> bool:
        """Enqueue an alert event without blocking. Returns False if dropped."""
        envelope = {
            "id": uuid.uuid4().hex,
            "event": event_type,
            "timestamp": utc_now(),
            "source": source or "smart-traffic",
            "data": dict(data or {}),
            "_dedup_key": dedup_key or event_type,
        }
        try:
            self._queue.put_nowait(envelope)
            return True
        except queue.Full:
            with self._lock:
                self._dropped_events += 1
            logger.warning(
                "alert queue full (%s); dropped event %s", self.queue_size, event_type
            )
            return False

    def send_test(self, rule: dict[str, Any]) -> dict[str, Any]:
        """Synchronously send a test webhook delivery for a rule and log the result."""
        envelope = {
            "id": uuid.uuid4().hex,
            "event": "test",
            "timestamp": utc_now(),
            "source": "smart-traffic",
            "data": {
                "message": "Test webhook delivery from Smart Traffic Management",
                "rule_id": rule["id"],
                "rule_name": rule["name"],
            },
        }
        return self._deliver(rule, envelope, max_attempts=1)

    def _within_cooldown(
        self, rule_id: int, dedup_key: str, cooldown_seconds: int
    ) -> bool:
        if cooldown_seconds <= 0:
            return False
        now = time.monotonic()
        key = (rule_id, dedup_key)
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and (now - last) < cooldown_seconds:
                return True
            self._last_sent[key] = now
        return False

    def _deliver(
        self,
        rule: dict[str, Any],
        envelope: dict[str, Any],
        *,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        event_type = str(envelope["event"])
        payload_obj = {
            "id": envelope["id"],
            "event": event_type,
            "timestamp": envelope["timestamp"],
            "source": envelope.get("source", "smart-traffic"),
            "data": envelope.get("data", {}),
        }
        body = json.dumps(payload_obj, separators=(",", ":"), sort_keys=False).encode(
            "utf-8"
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "SmartTraffic-Webhook/2.0",
            "X-Traffic-Event": event_type,
            "X-Traffic-Delivery": envelope["id"],
        }
        secret = rule.get("secret") or ""
        if secret:
            headers["X-Traffic-Signature"] = sign_payload(secret, body)

        target_url = str(rule["url"])
        started = time.perf_counter()

        # Re-validate SSRF before every outbound request.
        try:
            validate_webhook_url(
                target_url,
                allow_private=self.allow_private_urls,
                require_dns=not self.allow_private_urls,
                resolver=self._resolver,
            )
        except WebhookURLError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            error_msg = str(exc)
            delivery_id = self.db.log_webhook_delivery(
                rule["id"],
                rule["name"],
                event_type,
                target_url,
                "failed",
                http_status=None,
                attempts=1,
                error=error_msg,
                duration_ms=duration_ms,
            )
            with self._lock:
                self._failed_count += 1
            return {
                "id": delivery_id,
                "ts": utc_now(),
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "event_type": event_type,
                "target_url": target_url,
                "status": "failed",
                "http_status": None,
                "attempts": 1,
                "error": error_msg,
                "duration_ms": duration_ms,
            }

        attempts_limit = max(
            1, int(max_attempts if max_attempts is not None else self.max_retries)
        )
        http_status: int | None = None
        last_error = ""
        delivered = False
        attempts_used = 0

        for attempt in range(1, attempts_limit + 1):
            attempts_used = attempt
            code, err = self._sender(target_url, body, headers, self.timeout_seconds)
            http_status = code if code > 0 else None
            if 200 <= code < 300:
                delivered = True
                last_error = ""
                break
            last_error = err or (f"HTTP {code}" if code else "delivery failed")
            if attempt < attempts_limit:
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                if delay > 0 and self._stop.wait(delay):
                    break

        duration_ms = int((time.perf_counter() - started) * 1000)
        status = "delivered" if delivered else "failed"
        delivery_id = self.db.log_webhook_delivery(
            rule["id"],
            rule["name"],
            event_type,
            target_url,
            status,
            http_status=http_status,
            attempts=attempts_used,
            error=last_error,
            duration_ms=duration_ms,
        )
        with self._lock:
            if delivered:
                self._delivered_count += 1
            else:
                self._failed_count += 1
        return {
            "id": delivery_id,
            "ts": utc_now(),
            "rule_id": rule["id"],
            "rule_name": rule["name"],
            "event_type": event_type,
            "target_url": target_url,
            "status": status,
            "http_status": http_status,
            "attempts": attempts_used,
            "error": last_error,
            "duration_ms": duration_ms,
        }

    def _process_envelope(self, envelope: dict[str, Any]) -> None:
        event_type = str(envelope["event"])
        dedup_key = str(envelope.get("_dedup_key") or event_type)
        try:
            rules = self.db.list_webhook_rules(enabled_only=True)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("failed to load webhook rules: %s", exc)
            return

        for rule in rules:
            events = rule.get("events") or []
            if event_type not in events:
                continue
            cooldown = int(rule.get("cooldown_seconds", 60))
            if self._within_cooldown(int(rule["id"]), dedup_key, cooldown):
                continue
            try:
                self._deliver(rule, envelope)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "webhook delivery failed for rule %s: %s", rule.get("id"), exc
                )

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                envelope = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._process_envelope(envelope)
            finally:
                self._queue.task_done()
