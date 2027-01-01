"""Typed, stdlib-only Python REST client SDK for Smart Traffic Management."""

from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_NON_RETRYABLE_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404})


@dataclass(frozen=True)
class RetryConfig:
    """Retry and exponential backoff configuration for transient failures."""

    max_retries: int = 2
    backoff_seconds: float = 0.2
    retry_statuses: tuple[int, ...] = (429, 502, 503, 504)

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.backoff_seconds < 0:
            raise ValueError("backoff_seconds must be >= 0")


class TrafficAPIError(Exception):
    """Base exception for all Smart Traffic Management SDK errors."""

    def __init__(
        self,
        status_code: int | None,
        message: str,
        payload: Any = None,
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.payload = payload
        formatted = f"HTTP {status_code}: {message}" if status_code is not None else message
        super().__init__(formatted)


class TrafficAuthError(TrafficAPIError):
    """Raised on authentication or authorization failures (HTTP 401/403)."""


class TrafficRateLimitError(TrafficAPIError):
    """Raised when the API rate limit is exceeded (HTTP 429)."""


class TrafficConnectionError(TrafficAPIError):
    """Raised on network, DNS, or timeout failures."""


def _sanitize_url_for_repr(url: str) -> str:
    """Redact any embedded userinfo credentials from a URL for safe repr()."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"***@{host}"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def _decode_payload(raw_bytes: bytes, content_type: str) -> Any:
    """Decode an HTTP response body into JSON or text."""
    if not raw_bytes:
        return None
    text = raw_bytes.decode("utf-8", errors="replace")
    if "application/json" in content_type.lower():
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _extract_error_message(payload: Any, fallback: str) -> str:
    """Extract a human-readable error message from a parsed error payload."""
    if isinstance(payload, dict):
        for key in ("error", "message", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    return fallback


class TrafficClient:
    """Typed, stdlib-only REST client for the Smart Traffic Management API."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:5000",
        *,
        api_key: str | None = None,
        bearer_token: str | None = None,
        timeout: float = 10.0,
        retry_config: RetryConfig | None = None,
        user_agent: str = "smart-traffic-python-sdk/1.0",
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"base_url must be a valid http(s) URL, got {base_url!r}")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")

        self._base_url: str = base_url.strip().rstrip("/")
        self._api_key: str | None = api_key
        self._bearer_token: str | None = bearer_token
        self._timeout: float = float(timeout)
        self._retry_config: RetryConfig = retry_config or RetryConfig()
        self._user_agent: str = user_agent
        self._opener: urllib.request.OpenerDirector = urllib.request.build_opener()
        self._closed: bool = False

    @property
    def base_url(self) -> str:
        """Normalized base URL without trailing slash."""
        return self._base_url

    @property
    def timeout(self) -> float:
        """Per-request socket timeout in seconds."""
        return self._timeout

    @property
    def retry_config(self) -> RetryConfig:
        """Active retry configuration."""
        return self._retry_config

    @property
    def closed(self) -> bool:
        """Whether the client has been closed."""
        return self._closed

    def close(self) -> None:
        """Close the client and release underlying opener resources."""
        if not self._closed:
            self._closed = True
            self._opener.close()

    def __enter__(self) -> TrafficClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        api_key_display = "'***'" if self._api_key else "None"
        bearer_display = "'***'" if self._bearer_token else "None"
        safe_url = _sanitize_url_for_repr(self._base_url)
        return (
            f"TrafficClient(base_url={safe_url!r}, "
            f"api_key={api_key_display}, "
            f"bearer_token={bearer_display}, "
            f"timeout={self._timeout!r})"
        )

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> str:
        """Safely join base_url and endpoint path, preserving any base path prefix."""
        clean_path = "/" + path.lstrip("/")
        url = f"{self._base_url}{clean_path}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                query = urllib.parse.urlencode(filtered)
                url = f"{url}?{query}"
        return url

    def _build_headers(
        self,
        *,
        has_json_body: bool = False,
        accept: str = "application/json",
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": self._user_agent,
            "Accept": accept,
        }
        if self._api_key:
            headers["X-API-Key"] = self._api_key
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        if has_json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _should_retry_status(self, status_code: int) -> bool:
        if status_code in _NON_RETRYABLE_STATUSES:
            return False
        return status_code in self._retry_config.retry_statuses

    def _sleep_backoff(self, attempt: int) -> None:
        delay = self._retry_config.backoff_seconds * (2 ** attempt)
        if delay > 0:
            time.sleep(delay)

    def _raise_http_error(self, exc: urllib.error.HTTPError) -> None:
        status_code = exc.code
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        try:
            raw_body = exc.read()
        except OSError:
            raw_body = b""
        finally:
            exc.close()

        payload = _decode_payload(raw_body, content_type)
        fallback = str(exc.reason or f"HTTP {status_code}")
        message = _extract_error_message(payload, fallback)

        if status_code in (401, 403):
            raise TrafficAuthError(status_code, message, payload=payload) from exc
        if status_code == 429:
            raise TrafficRateLimitError(status_code, message, payload=payload) from exc
        raise TrafficAPIError(status_code, message, payload=payload) from exc

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        expect_json: bool = True,
    ) -> Any:
        if self._closed:
            raise RuntimeError("TrafficClient is closed")

        url = self._build_url(path, params=params)
        data = (
            json.dumps(json_body).encode("utf-8")
            if json_body is not None
            else None
        )
        headers = self._build_headers(
            has_json_body=json_body is not None,
            accept="application/json" if expect_json else "*/*",
        )

        max_retries = self._retry_config.max_retries
        for attempt in range(max_retries + 1):
            req = urllib.request.Request(
                url,
                data=data,
                headers=headers,
                method=method.upper(),
            )
            try:
                with self._opener.open(req, timeout=self._timeout) as resp:
                    raw = resp.read()
                    content_type = resp.headers.get("Content-Type", "")
                    if expect_json:
                        return _decode_payload(raw, content_type)
                    if "application/json" in content_type.lower():
                        return _decode_payload(raw, content_type)
                    return raw.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                if attempt < max_retries and self._should_retry_status(exc.code):
                    exc.close()
                    self._sleep_backoff(attempt)
                    continue
                self._raise_http_error(exc)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < max_retries:
                    self._sleep_backoff(attempt)
                    continue
                reason = getattr(exc, "reason", exc)
                raise TrafficConnectionError(None, str(reason), payload=None) from exc

        raise TrafficConnectionError(None, "Request failed after retries", payload=None)

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Check service liveness via ``GET /healthz``."""
        return self._request("GET", "/healthz")

    def stats(self, compact: bool = False) -> dict[str, Any]:
        """Fetch live traffic statistics via ``GET /api/stats``."""
        params: dict[str, Any] | None = {"compact": "1"} if compact else None
        return self._request("GET", "/api/stats", params=params)

    def violations(
        self,
        limit: int | None = None,
        lane: str | None = None,
        violation_type: str | None = None,
    ) -> dict[str, Any]:
        """Fetch traffic violations via ``GET /api/violations``."""
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if lane is not None:
            params["lane"] = lane
        if violation_type is not None:
            params["violation_type"] = violation_type
        return self._request("GET", "/api/violations", params=params or None)

    def signal_events(self, limit: int | None = None) -> dict[str, Any]:
        """Fetch recent signal transition events via ``GET /api/signals/events``."""
        params: dict[str, Any] | None = {"limit": limit} if limit is not None else None
        return self._request("GET", "/api/signals/events", params=params)

    def signals(self) -> dict[str, Any]:
        """Fetch current signal states via ``GET /api/signals``."""
        return self._request("GET", "/api/signals")

    def force_green(
        self,
        lane: str,
        duration: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Trigger a signal priority override via ``POST /api/override``."""
        if not lane or not lane.strip():
            raise ValueError("lane must be a non-empty string")
        payload: dict[str, Any] = {"lane": lane}
        if duration is not None:
            payload["duration"] = duration
        if reason:
            payload["reason"] = reason
        return self._request("POST", "/api/override", json_body=payload)

    def export_data(self, dataset: str = "stats", fmt: str = "json") -> Any:
        """Export dataset records via ``GET /api/export``."""
        params = {"dataset": dataset, "format": fmt}
        return self._request(
            "GET",
            "/api/export",
            params=params,
            expect_json=fmt.strip().lower() == "json",
        )
