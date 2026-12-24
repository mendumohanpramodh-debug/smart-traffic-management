"""Self-contained unit tests for core.tracing (stdlib-only, zero CV/YAML/YOLO deps)."""

from __future__ import annotations

import contextvars
import json
from pathlib import Path
import threading
import time

import pytest

from core.tracing import (
    InMemorySpanExporter,
    Span,
    TraceContext,
    Tracer,
    format_traceparent,
    generate_span_id,
    generate_trace_id,
    get_current_span,
    get_current_trace_context,
    parse_traceparent,
)


# ---------------------------------------------------------------------------
# W3C Trace Context (traceparent) parsing & formatting
# ---------------------------------------------------------------------------


def test_parse_traceparent_valid_and_roundtrip():
    header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = parse_traceparent(header)
    assert ctx is not None
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.span_id == "00f067aa0ba902b7"
    assert ctx.trace_flags == "01"
    assert ctx.sampled is True
    assert format_traceparent(ctx) == header
    assert ctx.to_traceparent() == header


def test_parse_traceparent_unsampled_and_ows():
    header = " \t 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00 \t "
    ctx = parse_traceparent(header)
    assert ctx is not None
    assert ctx.trace_flags == "00"
    assert ctx.sampled is False
    assert format_traceparent(ctx) == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00"


@pytest.mark.parametrize(
    "bad_header",
    [
        "",
        "   ",
        "not-a-traceparent",
        # Unsupported versions
        "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        # All-zero trace_id
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
        # All-zero span_id
        "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
        # Both all-zero
        "00-00000000000000000000000000000000-0000000000000000-01",
        # Uppercase hex (invalid per W3C spec)
        "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00F067AA0BA902B7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-0F",
        # Wrong lengths
        "00-4bf92f3577b34da6-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-1",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-001",
        # Non-hex characters
        "00-4bf92f3577b34da6a3ce929d0e0e473g-00f067aa0ba902b7-01",
        # Trailing newline / extra segments
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01\n",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
    ],
)
def test_parse_traceparent_rejects_invalid_and_all_zero(bad_header):
    assert parse_traceparent(bad_header) is None


def test_parse_traceparent_rejects_non_string():
    assert parse_traceparent(None) is None  # type: ignore[arg-type]
    assert parse_traceparent(12345) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_ctx",
    [
        TraceContext("0" * 32, "00f067aa0ba902b7", "01"),
        TraceContext("4bf92f3577b34da6a3ce929d0e0e4736", "0" * 16, "01"),
        TraceContext("short", "00f067aa0ba902b7", "01"),
        TraceContext("4bf92f3577b34da6a3ce929d0e0e4736", "short", "01"),
        TraceContext("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7", "zz"),
        TraceContext("4BF92F3577B34DA6A3CE929D0E0E4736", "00f067aa0ba902b7", "01"),
    ],
)
def test_format_traceparent_rejects_invalid_context(bad_ctx):
    with pytest.raises(ValueError):
        format_traceparent(bad_ctx)


def test_generate_ids_are_valid_w3c_hex():
    trace_id = generate_trace_id()
    span_id = generate_span_id()
    ctx = TraceContext(trace_id=trace_id, span_id=span_id)
    header = format_traceparent(ctx)
    assert parse_traceparent(header) == ctx


# ---------------------------------------------------------------------------
# Nested parent-child span propagation via contextvars
# ---------------------------------------------------------------------------


def test_nested_parent_child_propagation_and_context_restoration():
    exporter = InMemorySpanExporter()
    tracer = Tracer(service_name="smart-traffic-management", exporter=exporter)

    assert get_current_span() is None
    assert get_current_trace_context() is None

    with tracer.start_as_current_span("pipeline.frame", attributes={"frame_id": 1}) as root:
        assert get_current_span() is root
        assert get_current_trace_context() == root.context
        assert root.parent_span_id is None

        with tracer.start_as_current_span("detection.infer", attributes={"model": "yolo11m"}) as child1:
            assert get_current_span() is child1
            assert child1.trace_id == root.trace_id
            assert child1.parent_span_id == root.span_id
            assert child1.span_id != root.span_id

            with tracer.start_as_current_span("tracker.update") as grandchild:
                assert get_current_span() is grandchild
                assert grandchild.trace_id == root.trace_id
                assert grandchild.parent_span_id == child1.span_id

            # Context restored to child1 after grandchild exits
            assert get_current_span() is child1

        # Context restored to root after child1 exits
        assert get_current_span() is root

        with tracer.start_as_current_span("signal.evaluate") as child2:
            assert child2.trace_id == root.trace_id
            assert child2.parent_span_id == root.span_id
            assert child2.span_id != child1.span_id

    # Context fully cleared after root exits
    assert get_current_span() is None
    assert get_current_trace_context() is None

    spans = exporter.get_spans()
    assert [s.name for s in spans] == [
        "tracker.update",
        "detection.infer",
        "signal.evaluate",
        "pipeline.frame",
    ]
    for span in spans:
        assert span.status == "OK"
        assert span.error_message is None
        assert span.end_ns is not None
        assert span.end_ns >= span.start_ns
        assert span.duration_ms is not None
        assert span.duration_ms >= 0.0


def test_explicit_parent_context_from_traceparent():
    exporter = InMemorySpanExporter()
    tracer = Tracer(exporter=exporter)
    incoming = parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00")
    assert incoming is not None

    with tracer.start_as_current_span("http.request", parent_context=incoming) as parent:
        assert parent.trace_id == incoming.trace_id
        assert parent.parent_span_id == incoming.span_id
        assert parent.trace_flags == "00"
        assert parent.context.sampled is False

        with tracer.start_as_current_span("db.query") as child:
            assert child.trace_id == incoming.trace_id
            assert child.parent_span_id == parent.span_id
            assert child.trace_flags == "00"


def test_contextvars_isolation_across_copied_contexts():
    exporter = InMemorySpanExporter()
    tracer = Tracer(exporter=exporter)

    with tracer.start_as_current_span("outer") as outer:
        ctx_copy = contextvars.copy_context()

        def run_isolated():
            assert get_current_span() is outer
            with tracer.start_as_current_span("inner") as inner:
                assert inner.parent_span_id == outer.span_id
                assert inner.trace_id == outer.trace_id

        ctx_copy.run(run_isolated)
        assert get_current_span() is outer


# ---------------------------------------------------------------------------
# Exception status capture
# ---------------------------------------------------------------------------


def test_exception_sets_error_status_and_does_not_swallow():
    exporter = InMemorySpanExporter()
    tracer = Tracer(exporter=exporter)

    with pytest.raises(RuntimeError, match="camera disconnected"):
        with tracer.start_as_current_span("camera.read", attributes={"camera": "north"}) as span:
            time.sleep(0.001)
            raise RuntimeError("camera disconnected")

    # Context must be cleaned up even on exception
    assert get_current_span() is None

    spans = exporter.get_spans()
    assert len(spans) == 1
    recorded = spans[0]
    assert recorded is span
    assert recorded.status == "ERROR"
    assert recorded.error_message == "RuntimeError: camera disconnected"
    assert recorded.attributes["exception.type"] == "RuntimeError"
    assert recorded.attributes["exception.message"] == "camera disconnected"
    assert recorded.attributes["camera"] == "north"
    assert recorded.end_ns is not None
    assert recorded.duration_ms is not None
    assert recorded.duration_ms > 0.0


def test_tracer_works_without_exporter():
    tracer = Tracer(exporter=None)
    with tracer.start_as_current_span("noop.span") as span:
        span.set_attribute("lane", "north")
        span.set_attributes({"count": 4, "density": "medium"})
    assert span.status == "OK"
    assert span.end_ns is not None
    assert span.duration_ms is not None
    assert span.attributes == {"lane": "north", "count": 4, "density": "medium"}
    assert get_current_span() is None


# ---------------------------------------------------------------------------
# Thread-safe bounded InMemorySpanExporter
# ---------------------------------------------------------------------------


def test_in_memory_exporter_bounded_ring_buffer_and_clear():
    with pytest.raises(ValueError):
        InMemorySpanExporter(max_spans=0)

    exporter = InMemorySpanExporter(max_spans=3)
    tracer = Tracer(exporter=exporter)

    for idx in range(5):
        with tracer.start_as_current_span(f"span-{idx}"):
            pass

    assert len(exporter) == 3
    names = [s.name for s in exporter.get_spans()]
    assert names == ["span-2", "span-3", "span-4"]

    # Snapshot returned by get_spans() is decoupled from internal buffer
    snapshot = exporter.get_spans()
    exporter.clear()
    assert len(exporter) == 0
    assert exporter.get_spans() == []
    assert len(snapshot) == 3


def test_in_memory_exporter_thread_safety_and_thread_local_context():
    num_threads = 8
    spans_per_thread = 25
    exporter = InMemorySpanExporter(max_spans=num_threads * spans_per_thread * 2)
    tracer = Tracer(exporter=exporter)
    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        try:
            for i in range(spans_per_thread):
                with tracer.start_as_current_span(f"w{worker_id}-parent-{i}") as parent:
                    with tracer.start_as_current_span(f"w{worker_id}-child-{i}") as child:
                        assert child.trace_id == parent.trace_id
                        assert child.parent_span_id == parent.span_id
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    spans = exporter.get_spans()
    assert len(spans) == num_threads * spans_per_thread * 2
    assert len({s.span_id for s in spans}) == len(spans)


# ---------------------------------------------------------------------------
# JSON serialization
# ---------------------------------------------------------------------------


def test_span_and_exporter_json_serialization():
    exporter = InMemorySpanExporter()
    tracer = Tracer(service_name="intersection-alpha", exporter=exporter)

    with tracer.start_as_current_span(
        "video.process",
        attributes={"path": Path("data/demo.mp4"), "vehicles": 12},
    ) as span:
        pass

    as_dict = span.to_dict()
    assert set(as_dict.keys()) == {
        "name",
        "service_name",
        "trace_id",
        "span_id",
        "parent_span_id",
        "start_ns",
        "end_ns",
        "duration_ms",
        "attributes",
        "status",
        "error_message",
    }
    assert as_dict["name"] == "video.process"
    assert as_dict["service_name"] == "intersection-alpha"
    assert as_dict["status"] == "OK"
    assert as_dict["error_message"] is None

    # Mutating the returned dict must not mutate the span's attributes
    as_dict["attributes"]["vehicles"] = 999
    assert span.attributes["vehicles"] == 12

    decoded_span = json.loads(span.to_json())
    assert decoded_span["name"] == "video.process"
    assert decoded_span["trace_id"] == span.trace_id
    assert decoded_span["span_id"] == span.span_id
    assert decoded_span["attributes"]["path"] == "data/demo.mp4"
    assert decoded_span["attributes"]["vehicles"] == 12

    decoded_batch = json.loads(exporter.to_json())
    assert isinstance(decoded_batch, list)
    assert len(decoded_batch) == 1
    assert decoded_batch[0] == decoded_span
