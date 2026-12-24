"""Deterministic unit tests for the standalone HMAC-SHA256 webhook dispatcher."""

from __future__ import annotations

import http.server
import json
import threading
import urllib.error

import pytest

from core.webhooks import (
    WebhookDeliveryResult,
    WebhookDispatcher,
    WebhookEndpoint,
    sign_payload,
    validate_webhook_url,
    verify_signature,
)


class TestHmacSigning:
    def test_sign_and_verify_round_trip(self) -> None:
        secret = "whsec_test_secret_123"
        timestamp = 1_700_000_000
        body = b'{"event":"red_light","lane":"north"}'

        sig = sign_payload(secret, timestamp, body)

        assert sig.startswith("v1=")
        assert len(sig) == 3 + 64
        assert verify_signature(secret, timestamp, body, sig, now=1_700_000_010)
        assert verify_signature(secret, str(timestamp), body, sig, now=1_700_000_010)

    def test_verify_rejects_tampered_body_secret_timestamp_and_format(self) -> None:
        secret = "whsec_test_secret_123"
        timestamp = 1_700_000_000
        body = b'{"lane":"north","count":12}'
        sig = sign_payload(secret, timestamp, body)

        # Tampered body
        assert not verify_signature(secret, timestamp, b'{"lane":"north","count":13}', sig, now=timestamp)
        # Wrong secret
        assert not verify_signature("whsec_wrong", timestamp, body, sig, now=timestamp)
        # Tampered timestamp
        assert not verify_signature(secret, timestamp + 1, body, sig, now=timestamp)
        # Malformed signature (missing v1= prefix or wrong prefix)
        assert not verify_signature(secret, timestamp, body, sig[3:], now=timestamp)
        assert not verify_signature(secret, timestamp, body, "v2=" + sig[3:], now=timestamp)
        # Non-numeric timestamp
        assert not verify_signature(secret, "not-a-ts", body, sig, now=timestamp)

    def test_verify_rejects_replay_skew_past_and_future(self) -> None:
        secret = "whsec_replay"
        timestamp = 1_700_000_000
        body = b'{"ok":true}'
        sig = sign_payload(secret, timestamp, body)

        # Within default 300s skew (boundary inclusive)
        assert verify_signature(secret, timestamp, body, sig, max_skew_s=300, now=timestamp + 300)
        assert verify_signature(secret, timestamp, body, sig, max_skew_s=300, now=timestamp - 300)

        # Beyond skew in the past (stale replay)
        assert not verify_signature(secret, timestamp, body, sig, max_skew_s=300, now=timestamp + 301)
        # Beyond skew in the future
        assert not verify_signature(secret, timestamp, body, sig, max_skew_s=300, now=timestamp - 301)


class TestSsrfUrlValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "https://hooks.example.com/traffic",
            "http://93.184.216.34:8080/webhook",
            "https://[2001:4860:4860::8888]/events",
        ],
    )
    def test_allows_public_http_and_https_urls(self, url: str) -> None:
        assert validate_webhook_url(url) == url
        ep = WebhookEndpoint(endpoint_id="pub", url=url, secret="s3cr3t", events=("*",))
        assert ep.url == url

    @pytest.mark.parametrize(
        "bad_url",
        [
            "ftp://hooks.example.com/traffic",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://user:pass@hooks.example.com/traffic",
            "https://user@hooks.example.com/traffic",
            "http://localhost/hook",
            "http://localhost:5000/hook",
            "http://sub.localhost/hook",
            "http://127.0.0.1/hook",
            "http://127.0.0.1:8080/hook",
            "http://0.0.0.0/hook",
            "http://10.0.0.1/hook",
            "http://172.16.0.1/hook",
            "http://192.168.1.10/hook",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/hook",
            "http://[::1]/hook",
            "http://[fe80::1]/hook",
            "http://[fc00::1]/hook",
            "http://[::ffff:127.0.0.1]/hook",
            "http://[::ffff:169.254.169.254]/hook",
        ],
    )
    def test_blocks_unsafe_schemes_credentials_and_private_ips(self, bad_url: str) -> None:
        with pytest.raises(ValueError):
            WebhookEndpoint(endpoint_id="bad", url=bad_url, secret="s3cr3t")

    @pytest.mark.parametrize(
        "private_url",
        [
            "http://127.0.0.1:8080/hook",
            "http://localhost:5000/hook",
            "http://10.0.0.5/hook",
            "http://192.168.1.25/hook",
            "http://[::1]:8000/hook",
        ],
    )
    def test_allow_private_urls_permits_private_and_loopback(self, private_url: str) -> None:
        ep = WebhookEndpoint(
            endpoint_id="internal",
            url=private_url,
            secret="s3cr3t",
            allow_private_urls=True,
        )
        assert ep.url == private_url

    def test_allow_private_urls_still_blocks_credentials_and_bad_schemes(self) -> None:
        with pytest.raises(ValueError):
            WebhookEndpoint(
                endpoint_id="bad-creds",
                url="http://admin:secret@127.0.0.1/hook",
                secret="s3cr3t",
                allow_private_urls=True,
            )
        with pytest.raises(ValueError):
            WebhookEndpoint(
                endpoint_id="bad-scheme",
                url="file:///etc/passwd",
                secret="s3cr3t",
                allow_private_urls=True,
            )


class TestWebhookDispatcher:
    def test_event_filtering_exact_wildcard_and_disabled(self) -> None:
        calls: list[str] = []

        def transport(url, headers, body, timeout_s):
            calls.append(url)
            return 200, "ok"

        endpoints = [
            WebhookEndpoint(
                endpoint_id="exact",
                url="https://exact.example.com/wh",
                secret="sec1",
                events=("violation.red_light",),
            ),
            WebhookEndpoint(
                endpoint_id="wildcard",
                url="https://wild.example.com/wh",
                secret="sec2",
                events=("*",),
            ),
            WebhookEndpoint(
                endpoint_id="other",
                url="https://other.example.com/wh",
                secret="sec3",
                events=("signal.changed",),
            ),
            WebhookEndpoint(
                endpoint_id="disabled",
                url="https://disabled.example.com/wh",
                secret="sec4",
                events=("*",),
                enabled=False,
            ),
            WebhookEndpoint(
                endpoint_id="empty",
                url="https://empty.example.com/wh",
                secret="sec5",
                events=(),
            ),
        ]

        dispatcher = WebhookDispatcher(endpoints, transport=transport, sleep_fn=lambda _: None)
        results = dispatcher.dispatch("violation.red_light", {"lane": "north"}, delivery_id="del-1", now=1_700_000_000)

        assert [r.endpoint_id for r in results] == ["exact", "wildcard"]
        assert calls == ["https://exact.example.com/wh", "https://wild.example.com/wh"]
        assert all(r.delivered for r in results)

    def test_2xx_immediate_success_headers_signature_and_to_dict(self) -> None:
        captured: list[tuple[str, dict[str, str], bytes, float]] = []
        sleeps: list[float] = []

        def transport(url, headers, body, timeout_s):
            captured.append((url, dict(headers), body, timeout_s))
            return 204, ""

        endpoint = WebhookEndpoint(
            endpoint_id="ep-1",
            url="https://hooks.example.com/events",
            secret="whsec_live",
            events=("signal.changed",),
            timeout_s=3.5,
        )
        dispatcher = WebhookDispatcher([endpoint], transport=transport, sleep_fn=sleeps.append)

        payload = {"lane": "east", "phase": "GREEN"}
        now = 1_700_001_234
        results = dispatcher.dispatch("signal.changed", payload, delivery_id="del-abc", now=now)

        assert len(results) == 1
        assert sleeps == []
        result = results[0]
        assert isinstance(result, WebhookDeliveryResult)
        assert result.delivered is True
        assert result.status_code == 204
        assert result.attempts == 1
        assert result.error is None
        assert result.delivery_id == "del-abc"
        assert result.duration_ms >= 0.0

        as_dict = result.to_dict()
        assert as_dict["endpoint_id"] == "ep-1"
        assert as_dict["event_type"] == "signal.changed"
        assert as_dict["delivered"] is True
        assert as_dict["status_code"] == 204
        assert as_dict["attempts"] == 1
        assert as_dict["error"] is None
        assert as_dict["delivery_id"] == "del-abc"

        url, headers, body, timeout_s = captured[0]
        assert url == "https://hooks.example.com/events"
        assert timeout_s == 3.5
        assert json.loads(body.decode("utf-8")) == payload
        assert headers["Content-Type"] == "application/json"
        assert headers["X-Traffic-Event"] == "signal.changed"
        assert headers["X-Traffic-Delivery-ID"] == "del-abc"
        assert headers["X-Traffic-Timestamp"] == str(now)
        assert verify_signature(
            "whsec_live",
            headers["X-Traffic-Timestamp"],
            body,
            headers["X-Traffic-Signature"],
            now=now,
        )

    def test_retries_on_5xx_and_429_with_exponential_backoff_and_cap(self) -> None:
        responses = iter([(503, "unavailable"), (429, "rate limited"), (500, "err"), (200, "ok")])
        sleeps: list[float] = []

        def transport(url, headers, body, timeout_s):
            return next(responses)

        endpoint = WebhookEndpoint(
            endpoint_id="ep-retry",
            url="https://hooks.example.com/retry",
            secret="whsec_retry",
            events=("*",),
            max_retries=3,
        )
        dispatcher = WebhookDispatcher(
            [endpoint],
            transport=transport,
            sleep_fn=sleeps.append,
            base_backoff_s=1.0,
            max_backoff_s=3.0,
        )

        results = dispatcher.dispatch("violation.footpath", {"track_id": 7}, delivery_id="del-r", now=1_700_000_000)

        assert len(results) == 1
        res = results[0]
        assert res.delivered is True
        assert res.status_code == 200
        assert res.attempts == 4
        assert res.error is None
        # Exponential backoff: 1.0, 2.0, min(3.0, 4.0) -> 3.0
        assert sleeps == [1.0, 2.0, 3.0]

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
    def test_4xx_other_than_429_is_never_retried(self, status_code: int) -> None:
        attempts = 0
        sleeps: list[float] = []

        def transport(url, headers, body, timeout_s):
            nonlocal attempts
            attempts += 1
            return status_code, "bad request"

        endpoint = WebhookEndpoint(
            endpoint_id="ep-4xx",
            url="https://hooks.example.com/client-err",
            secret="whsec_4xx",
            events=("*",),
            max_retries=3,
        )
        dispatcher = WebhookDispatcher([endpoint], transport=transport, sleep_fn=sleeps.append)

        results = dispatcher.dispatch("violation.red_light", {"id": 1}, delivery_id="del-4xx", now=1_700_000_000)

        assert attempts == 1
        assert sleeps == []
        res = results[0]
        assert res.delivered is False
        assert res.status_code == status_code
        assert res.attempts == 1
        assert res.error is not None
        assert str(status_code) in res.error

    def test_exhausted_retries_on_5xx(self) -> None:
        sleeps: list[float] = []

        def transport(url, headers, body, timeout_s):
            return 502, "bad gateway"

        endpoint = WebhookEndpoint(
            endpoint_id="ep-exhaust",
            url="https://hooks.example.com/down",
            secret="whsec_down",
            events=("*",),
            max_retries=2,
        )
        dispatcher = WebhookDispatcher(
            [endpoint],
            transport=transport,
            sleep_fn=sleeps.append,
            base_backoff_s=0.5,
            max_backoff_s=10.0,
        )

        results = dispatcher.dispatch("system.alert", {"severity": "high"}, delivery_id="del-ex", now=1_700_000_000)

        res = results[0]
        assert res.delivered is False
        assert res.status_code == 502
        assert res.attempts == 3
        assert sleeps == [0.5, 1.0]
        assert res.error == "HTTP 502: bad gateway"

    def test_retries_and_exhausts_on_network_exceptions(self) -> None:
        sleeps: list[float] = []

        def transport(url, headers, body, timeout_s):
            raise urllib.error.URLError("connection refused")

        endpoint = WebhookEndpoint(
            endpoint_id="ep-net",
            url="https://hooks.example.com/unreachable",
            secret="whsec_net",
            events=("*",),
            max_retries=2,
        )
        dispatcher = WebhookDispatcher(
            [endpoint],
            transport=transport,
            sleep_fn=sleeps.append,
            base_backoff_s=0.25,
            max_backoff_s=5.0,
        )

        results = dispatcher.dispatch("system.alert", {"msg": "ping"}, delivery_id="del-net", now=1_700_000_000)

        res = results[0]
        assert res.delivered is False
        assert res.status_code is None
        assert res.attempts == 3
        assert sleeps == [0.25, 0.5]
        assert res.error is not None
        assert "URLError" in res.error

    def test_default_urllib_transport_end_to_end(self) -> None:
        received: list[tuple[str, dict[str, str], bytes]] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                if self.path == "/ok":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"accepted")
                elif self.path == "/bad":
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"invalid payload")
                else:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1/")
                    self.end_headers()

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            now = 1_700_005_000
            endpoints = [
                WebhookEndpoint(
                    endpoint_id="local-ok",
                    url=f"http://127.0.0.1:{port}/ok",
                    secret="whsec_local",
                    events=("violation.red_light",),
                    allow_private_urls=True,
                ),
                WebhookEndpoint(
                    endpoint_id="local-bad",
                    url=f"http://127.0.0.1:{port}/bad",
                    secret="whsec_local",
                    events=("violation.red_light",),
                    allow_private_urls=True,
                ),
                WebhookEndpoint(
                    endpoint_id="local-redir",
                    url=f"http://127.0.0.1:{port}/redir",
                    secret="whsec_local",
                    events=("violation.red_light",),
                    allow_private_urls=True,
                ),
            ]
            dispatcher = WebhookDispatcher(endpoints, sleep_fn=lambda _: None)
            results = dispatcher.dispatch(
                "violation.red_light",
                {"lane": "south", "speed": 42},
                delivery_id="del-e2e",
                now=now,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

        by_id = {r.endpoint_id: r for r in results}
        assert by_id["local-ok"].delivered is True
        assert by_id["local-ok"].status_code == 200
        assert by_id["local-ok"].attempts == 1

        assert by_id["local-bad"].delivered is False
        assert by_id["local-bad"].status_code == 400
        assert by_id["local-bad"].attempts == 1

        # Redirects are not followed and not retried.
        assert by_id["local-redir"].delivered is False
        assert by_id["local-redir"].status_code == 302
        assert by_id["local-redir"].attempts == 1

        ok_req = next(item for item in received if item[0] == "/ok")
        _, headers, body = ok_req
        assert headers["x-traffic-event"] == "violation.red_light"
        assert headers["x-traffic-delivery-id"] == "del-e2e"
        assert headers["x-traffic-timestamp"] == str(now)
        assert verify_signature(
            "whsec_local",
            headers["x-traffic-timestamp"],
            body,
            headers["x-traffic-signature"],
            now=now,
        )

