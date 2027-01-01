"""Lightweight, stdlib-only OpenTelemetry-compatible tracing hooks and W3C Trace Context utilities."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import re
import secrets
import threading
import time
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "InMemorySpanExporter",
    "Span",
    "SpanExporter",
    "TraceContext",
    "Tracer",
    "format_traceparent",
    "generate_span_id",
    "generate_trace_id",
    "get_current_span",
    "get_current_trace_context",
    "parse_traceparent",
]

_TRACE_ID_RE = re.compile(r"[0-9a-f]{32}")
_SPAN_ID_RE = re.compile(r"[0-9a-f]{16}")
_TRACE_FLAGS_RE = re.compile(r"[0-9a-f]{2}")
_TRACEPARENT_RE = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")

_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16


def _is_valid_trace_id(trace_id: str) -> bool:
    return (
        isinstance(trace_id, str)
        and _TRACE_ID_RE.fullmatch(trace_id) is not None
        and trace_id != _ZERO_TRACE_ID
    )


def _is_valid_span_id(span_id: str) -> bool:
    return (
        isinstance(span_id, str)
        and _SPAN_ID_RE.fullmatch(span_id) is not None
        and span_id != _ZERO_SPAN_ID
    )


def _is_valid_trace_flags(trace_flags: str) -> bool:
    return isinstance(trace_flags, str) and _TRACE_FLAGS_RE.fullmatch(trace_flags) is not None


def generate_trace_id() -> str:
    """Generate a random non-zero 16-byte (32 lowercase hex chars) W3C trace ID."""
    while True:
        trace_id = secrets.token_hex(16)
        if trace_id != _ZERO_TRACE_ID:
            return trace_id


def generate_span_id() -> str:
    """Generate a random non-zero 8-byte (16 lowercase hex chars) W3C span ID."""
    while True:
        span_id = secrets.token_hex(8)
        if span_id != _ZERO_SPAN_ID:
            return span_id


@dataclass(frozen=True)
class TraceContext:
    """Immutable W3C Trace Context (`traceparent`) representation."""

    trace_id: str
    span_id: str
    trace_flags: str = "01"

    @property
    def sampled(self) -> bool:
        """Return True if the W3C sampled flag (LSB of trace_flags) is set."""
        if not _is_valid_trace_flags(self.trace_flags):
            return False
        return bool(int(self.trace_flags, 16) & 0x01)

    def to_traceparent(self) -> str:
        """Format this context as a W3C `traceparent` header value."""
        return format_traceparent(self)


def parse_traceparent(header: str) -> TraceContext | None:
    """Parse a W3C `traceparent` header strictly following `00-<32-hex>-<16-hex>-<2-hex>`.

    Returns ``None`` if the header is malformed, uses an unsupported version,
    contains non-lowercase hex characters, or has an all-zero ``trace_id`` or
    ``span_id``.
    """
    if not isinstance(header, str):
        return None
    cleaned = header.strip(" \t")
    match = _TRACEPARENT_RE.fullmatch(cleaned)
    if match is None:
        return None
    trace_id, span_id, trace_flags = match.groups()
    if trace_id == _ZERO_TRACE_ID or span_id == _ZERO_SPAN_ID:
        return None
    return TraceContext(trace_id=trace_id, span_id=span_id, trace_flags=trace_flags)


def format_traceparent(ctx: TraceContext) -> str:
    """Format a :class:`TraceContext` into a strict W3C `traceparent` header string.

    Raises ``ValueError`` if ``trace_id``, ``span_id``, or ``trace_flags`` do not
    conform to W3C `00-<32-hex>-<16-hex>-<2-hex>` or if ``trace_id`` / ``span_id``
    are all zeros.
    """
    if not isinstance(ctx, TraceContext):
        raise TypeError("ctx must be a TraceContext instance")
    if not _is_valid_trace_id(ctx.trace_id):
        raise ValueError(f"Invalid W3C trace_id: {ctx.trace_id!r}")
    if not _is_valid_span_id(ctx.span_id):
        raise ValueError(f"Invalid W3C span_id: {ctx.span_id!r}")
    if not _is_valid_trace_flags(ctx.trace_flags):
        raise ValueError(f"Invalid W3C trace_flags: {ctx.trace_flags!r}")
    return f"00-{ctx.trace_id}-{ctx.span_id}-{ctx.trace_flags}"


@dataclass
class Span:
    """OpenTelemetry-compatible span record."""

    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    start_ns: int = 0
    end_ns: int | None = None
    duration_ms: float | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "OK"
    error_message: str | None = None
    service_name: str = "smart-traffic-management"
    trace_flags: str = "01"

    @property
    def context(self) -> TraceContext:
        """Return the :class:`TraceContext` identifying this span."""
        return TraceContext(
            trace_id=self.trace_id,
            span_id=self.span_id,
            trace_flags=self.trace_flags,
        )

    @property
    def traceparent(self) -> str:
        """Return the W3C `traceparent` header string for this span."""
        return format_traceparent(self.context)

    def set_attribute(self, key: str, value: Any) -> None:
        """Set a single span attribute."""
        self.attributes[key] = value

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        """Merge multiple attributes into the span."""
        self.attributes.update(attributes)

    def record_exception(self, exc: BaseException) -> None:
        """Mark the span as errored and capture exception metadata."""
        self.status = "ERROR"
        exc_type = type(exc).__name__
        exc_msg = str(exc)
        self.error_message = f"{exc_type}: {exc_msg}" if exc_msg else exc_type
        self.attributes["exception.type"] = exc_type
        self.attributes["exception.message"] = exc_msg

    def to_dict(self) -> dict[str, Any]:
        """Convert the span into a JSON-serializable dictionary."""
        return {
            "name": self.name,
            "service_name": self.service_name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ms": self.duration_ms,
            "attributes": dict(self.attributes),
            "status": self.status,
            "error_message": self.error_message,
        }

    def to_json(self) -> str:
        """Serialize the span to a JSON string."""
        return json.dumps(self.to_dict(), default=str)


@runtime_checkable
class SpanExporter(Protocol):
    """Protocol for span exporters compatible with :class:`Tracer`."""

    def export(self, span: Span) -> None:
        """Export a completed span."""


class InMemorySpanExporter:
    """Thread-safe bounded ring-buffer exporter for tests and diagnostics."""

    def __init__(self, max_spans: int = 1000) -> None:
        if max_spans < 1:
            raise ValueError("max_spans must be >= 1")
        self._max_spans = max_spans
        self._lock = threading.Lock()
        self._spans: deque[Span] = deque(maxlen=max_spans)

    @property
    def max_spans(self) -> int:
        return self._max_spans

    def export(self, span: Span) -> None:
        """Append a finished span to the bounded ring buffer."""
        with self._lock:
            self._spans.append(span)

    def get_spans(self) -> list[Span]:
        """Return a snapshot list of all currently buffered spans in FIFO order."""
        with self._lock:
            return list(self._spans)

    def clear(self) -> None:
        """Remove all buffered spans."""
        with self._lock:
            self._spans.clear()

    def to_json(self) -> str:
        """Serialize all buffered spans to a JSON array string."""
        return json.dumps([span.to_dict() for span in self.get_spans()], default=str)

    def __len__(self) -> int:
        with self._lock:
            return len(self._spans)


_CURRENT_SPAN: ContextVar[Span | None] = ContextVar("smart_traffic_current_span", default=None)


def get_current_span() -> Span | None:
    """Return the currently active :class:`Span` in this execution context, if any."""
    return _CURRENT_SPAN.get()


def get_current_trace_context() -> TraceContext | None:
    """Return the :class:`TraceContext` of the currently active span, if any."""
    span = _CURRENT_SPAN.get()
    return span.context if span is not None else None


class Tracer:
    """Lightweight OpenTelemetry-compatible tracer backed by :mod:`contextvars`."""

    def __init__(
        self,
        service_name: str = "smart-traffic-management",
        exporter: SpanExporter | None = None,
    ) -> None:
        self.service_name = service_name
        self.exporter = exporter

    @contextmanager
    def start_as_current_span(
        self,
        name: str,
        attributes: Mapping[str, Any] | None = None,
        parent_context: TraceContext | None = None,
    ) -> Iterator[Span]:
        """Start a span, bind it to the current context, and export it on exit.

        If ``parent_context`` is supplied, the new span joins that trace and sets
        ``parent_span_id`` to ``parent_context.span_id``. Otherwise, if a span is
        already active in the current :class:`contextvars.Context`, the new span
        becomes its child. If neither is present, a new root trace is started.

        Exceptions raised inside the ``with`` block are recorded on the span
        (setting ``status="ERROR"`` and ``error_message``) and re-raised without
        being swallowed.
        """
        if parent_context is not None:
            # Validate supplied parent_context eagerly to keep trace IDs W3C-compliant.
            format_traceparent(parent_context)
            trace_id = parent_context.trace_id
            parent_span_id: str | None = parent_context.span_id
            trace_flags = parent_context.trace_flags
        else:
            active = _CURRENT_SPAN.get()
            if active is not None:
                trace_id = active.trace_id
                parent_span_id = active.span_id
                trace_flags = active.trace_flags
            else:
                trace_id = generate_trace_id()
                parent_span_id = None
                trace_flags = "01"

        start_ns = time.time_ns()
        mono_start = time.monotonic_ns()
        span = Span(
            name=name,
            trace_id=trace_id,
            span_id=generate_span_id(),
            parent_span_id=parent_span_id,
            start_ns=start_ns,
            attributes=dict(attributes) if attributes else {},
            status="OK",
            error_message=None,
            service_name=self.service_name,
            trace_flags=trace_flags,
        )

        token = _CURRENT_SPAN.set(span)
        try:
            yield span
        except BaseException as exc:
            span.record_exception(exc)
            raise
        finally:
            elapsed_ns = time.monotonic_ns() - mono_start
            span.end_ns = span.start_ns + elapsed_ns
            span.duration_ms = elapsed_ns / 1_000_000.0
            _CURRENT_SPAN.reset(token)
            if self.exporter is not None:
                self.exporter.export(span)
