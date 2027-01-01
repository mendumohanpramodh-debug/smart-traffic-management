"""Tests for gunicorn.conf.py and the production wsgi.py entrypoint."""

from __future__ import annotations

import importlib
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

ROOT = Path(__file__).resolve().parent.parent
GUNICORN_CONF = ROOT / "gunicorn.conf.py"


def _load_gunicorn_conf() -> dict:
    return runpy.run_path(str(GUNICORN_CONF))


def _clear_gunicorn_env(monkeypatch) -> None:
    for var in (
        "GUNICORN_BIND",
        "GUNICORN_THREADS",
        "GUNICORN_TIMEOUT",
        "GUNICORN_GRACEFUL_TIMEOUT",
        "GUNICORN_KEEPALIVE",
        "GUNICORN_LOG_LEVEL",
        "TRAFFIC_LOG_LEVEL",
        "WEB_CONCURRENCY",
        "GUNICORN_WORKERS",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# gunicorn.conf.py tests
# ---------------------------------------------------------------------------
def test_gunicorn_conf_defaults(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    cfg = _load_gunicorn_conf()

    assert cfg["bind"] == "0.0.0.0:5000"
    assert cfg["workers"] == 1
    assert cfg["worker_class"] == "gthread"
    assert cfg["threads"] == 8
    assert cfg["timeout"] == 120
    assert cfg["graceful_timeout"] == 30
    assert cfg["keepalive"] == 5
    assert cfg["preload_app"] is False
    assert cfg["loglevel"] == "info"
    assert cfg["accesslog"] == "-"
    assert cfg["errorlog"] == "-"
    assert "status=%(s)s" in cfg["access_log_format"]


def test_gunicorn_conf_env_overrides(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    monkeypatch.setenv("GUNICORN_BIND", "127.0.0.1:8080")
    monkeypatch.setenv("GUNICORN_THREADS", "16")
    monkeypatch.setenv("GUNICORN_TIMEOUT", "180")
    monkeypatch.setenv("GUNICORN_GRACEFUL_TIMEOUT", "45")
    monkeypatch.setenv("GUNICORN_KEEPALIVE", "10")

    cfg = _load_gunicorn_conf()

    assert cfg["bind"] == "127.0.0.1:8080"
    assert cfg["threads"] == 16
    assert cfg["timeout"] == 180
    assert cfg["graceful_timeout"] == 45
    assert cfg["keepalive"] == 10


def test_gunicorn_conf_invalid_ints_fall_back_safely(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    monkeypatch.setenv("GUNICORN_THREADS", "not-a-number")
    monkeypatch.setenv("GUNICORN_TIMEOUT", "0")
    monkeypatch.setenv("GUNICORN_KEEPALIVE", "-3")

    cfg = _load_gunicorn_conf()

    assert cfg["threads"] == 8
    assert cfg["timeout"] == 1
    assert cfg["keepalive"] == 1


def test_gunicorn_conf_single_worker_invariant(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    monkeypatch.setenv("GUNICORN_WORKERS", "8")

    cfg = _load_gunicorn_conf()

    assert cfg["workers"] == 1
    assert cfg["preload_app"] is False


def test_gunicorn_conf_log_level_resolution(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    monkeypatch.setenv("TRAFFIC_LOG_LEVEL", "DEBUG")
    assert _load_gunicorn_conf()["loglevel"] == "debug"

    monkeypatch.setenv("TRAFFIC_LOG_LEVEL", "WARN")
    assert _load_gunicorn_conf()["loglevel"] == "warning"

    # GUNICORN_LOG_LEVEL takes precedence over TRAFFIC_LOG_LEVEL.
    monkeypatch.setenv("GUNICORN_LOG_LEVEL", "ERROR")
    assert _load_gunicorn_conf()["loglevel"] == "error"

    # Invalid values fall back to "info".
    monkeypatch.setenv("GUNICORN_LOG_LEVEL", "verbose-invalid")
    assert _load_gunicorn_conf()["loglevel"] == "info"


def test_gunicorn_hooks_on_starting_and_worker_exit(monkeypatch):
    _clear_gunicorn_env(monkeypatch)
    cfg = _load_gunicorn_conf()

    server = SimpleNamespace(log=MagicMock())
    worker = SimpleNamespace(pid=4242)

    cfg["on_starting"](server)
    assert server.log.info.called

    # Simulate an imported wsgi module with a live worker and verify clean stop.
    mock_live_worker = MagicMock()
    fake_app = SimpleNamespace(extensions={"traffic": {"worker": mock_live_worker}})
    monkeypatch.setitem(sys.modules, "wsgi", SimpleNamespace(app=fake_app))

    cfg["worker_exit"](server, worker)
    mock_live_worker.stop.assert_called_once_with(timeout=5.0)
    assert server.log.info.call_count >= 2


# ---------------------------------------------------------------------------
# wsgi.py tests
# ---------------------------------------------------------------------------
def test_wsgi_import_without_worker_and_healthz(config_file, monkeypatch):
    monkeypatch.setenv("TRAFFIC_CONFIG", str(config_file))
    monkeypatch.setenv("TRAFFIC_DISABLE_WORKER", "1")
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_TRUST_PROXY", raising=False)
    monkeypatch.delitem(sys.modules, "wsgi", raising=False)

    wsgi_mod = importlib.import_module("wsgi")

    assert isinstance(wsgi_mod.app, Flask)
    assert wsgi_mod.application is wsgi_mod.app
    assert not isinstance(wsgi_mod.app.wsgi_app, ProxyFix)

    traffic = wsgi_mod.app.extensions["traffic"]
    assert traffic["worker_enabled"] is False
    assert traffic["worker"].running is False
    assert traffic["worker"]._thread is None

    client = wsgi_mod.app.test_client()
    response = client.get("/healthz")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "ok"
    assert "version" in payload


def test_wsgi_applies_proxy_fix_when_trust_proxy_enabled(config_file, monkeypatch):
    monkeypatch.setenv("TRAFFIC_CONFIG", str(config_file))
    monkeypatch.setenv("TRAFFIC_DISABLE_WORKER", "1")
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.setenv("TRAFFIC_TRUST_PROXY", "1")
    monkeypatch.delitem(sys.modules, "wsgi", raising=False)

    wsgi_mod = importlib.import_module("wsgi")
    assert isinstance(wsgi_mod.app.wsgi_app, ProxyFix)

    response = wsgi_mod.app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"
