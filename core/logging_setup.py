"""Logging setup shared by the CLI and the web dashboard."""

from __future__ import annotations

from contextvars import ContextVar, Token
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path

_CONFIGURED = False
_REQUEST_ID: ContextVar[str | None] = ContextVar("traffic_request_id", default=None)

_TEXT_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
_TEXT_DATEFMT = "%Y-%m-%d %H:%M:%S"


def get_request_id() -> str | None:
    """Return the active correlation ID for the current execution context."""
    return _REQUEST_ID.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    """Bind a correlation ID to the current execution context."""
    return _REQUEST_ID.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the correlation ID contextvar using the token from ``set_request_id``."""
    _REQUEST_ID.reset(token)


class RequestIdFilter(logging.Filter):
    """Attach the active contextvar ``request_id`` to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = get_request_id()
        return True


class JsonLogFormatter(logging.Formatter):
    """Format log records as single-line structured JSON using stdlib ``json``."""

    def format(self, record: logging.LogRecord) -> str:
        timestamp = (
            datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        payload: dict[str, object] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        request_id = getattr(record, "request_id", None) or get_request_id()
        if request_id:
            payload["request_id"] = request_id

        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = record.exc_text or self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exception"] = record.exc_text

        return json.dumps(payload, ensure_ascii=False)


def _build_formatter(log_format: str | None = None) -> logging.Formatter:
    fmt = (log_format if log_format is not None else os.environ.get("TRAFFIC_LOG_FORMAT", "text")).strip().lower()
    if fmt == "json":
        return JsonLogFormatter()
    return logging.Formatter(_TEXT_FORMAT, datefmt=_TEXT_DATEFMT)


def setup_logging(
    level: str = "INFO",
    log_dir: str | Path = "logs",
    log_format: str | None = None,
) -> logging.Logger:
    """Configure root logging once: console + rotating file."""
    global _CONFIGURED
    logger = logging.getLogger("traffic")
    if _CONFIGURED:
        return logger

    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    formatter = _build_formatter(log_format)
    req_filter = RequestIdFilter()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    console.addFilter(req_filter)

    file_handler = RotatingFileHandler(
        log_path / "traffic.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(req_filter)

    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    root.addHandler(console)
    root.addHandler(file_handler)

    # Quiet noisy third-party loggers unless debugging.
    for noisy in ("ultralytics", "urllib3", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True
    logger.info("logging initialised (level=%s, dir=%s)", level, log_path)
    return logger
