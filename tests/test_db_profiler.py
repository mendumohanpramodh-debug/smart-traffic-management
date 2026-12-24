from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from core.db import Database
from core.db_profiler import (
    STANDARD_QUERIES,
    AuditReport,
    PlanRow,
    QueryPlan,
    QueryProfiler,
    audit_standard_queries,
    explain_query_plan,
    redact_sql,
)


def _make_indexed_conn(*, use_row_factory: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    if use_row_factory:
        conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            lane_id TEXT NOT NULL,
            kind TEXT NOT NULL
        );
        CREATE INDEX idx_events_ts ON events(ts);
        CREATE INDEX idx_events_ts_kind ON events(ts, kind);
        """
    )
    return conn


def test_explain_query_plan_distinguishes_indexed_lookup_vs_full_scan():
    conn = _make_indexed_conn(use_row_factory=False)
    try:
        indexed_plan = explain_query_plan(
            conn,
            "SELECT COUNT(*) FROM events WHERE ts >= ?",
            ("2026-01-01T00:00:00+00:00",),
        )
        assert isinstance(indexed_plan, QueryPlan)
        assert indexed_plan.uses_full_scan is False
        assert indexed_plan.full_scan_tables == ()
        assert len(indexed_plan.rows) >= 1
        assert isinstance(indexed_plan.rows[0], PlanRow)
        assert any("USING COVERING INDEX idx_events_ts" in d for d in indexed_plan.details)

        full_scan_plan = explain_query_plan(
            conn,
            "SELECT * FROM events WHERE lane_id = ?",
            ("north",),
        )
        assert full_scan_plan.uses_full_scan is True
        assert full_scan_plan.full_scan_tables == ("events",)
        assert any(d.startswith("SCAN events") for d in full_scan_plan.details)
    finally:
        conn.close()


def test_explain_query_plan_covering_index_scan_not_flagged_as_full_scan():
    conn = _make_indexed_conn(use_row_factory=True)
    try:
        # Ordering purely by indexed column produces SCAN events USING COVERING INDEX idx_events_ts
        plan = explain_query_plan(conn, "SELECT ts FROM events ORDER BY ts")
        assert plan.uses_full_scan is False
        assert plan.full_scan_tables == ()
        assert any("USING COVERING INDEX" in d for d in plan.details)

        # Already prefixed EXPLAIN QUERY PLAN works without double-prefixing
        prefixed = explain_query_plan(conn, "EXPLAIN QUERY PLAN SELECT * FROM events WHERE lane_id = ?", ("west",))
        assert prefixed.uses_full_scan is True
        assert prefixed.full_scan_tables == ("events",)
        assert prefixed.sql == "SELECT * FROM events WHERE lane_id = ?"
        as_dict = prefixed.to_dict()
        assert as_dict["uses_full_scan"] is True
        assert as_dict["full_scan_tables"] == ["events"]
    finally:
        conn.close()


def test_explain_query_plan_rejects_empty_sql():
    conn = _make_indexed_conn()
    try:
        with pytest.raises(ValueError, match="non-empty"):
            explain_query_plan(conn, "   ")
    finally:
        conn.close()


def test_redact_sql_scrubs_literals_comments_and_truncates():
    raw = (
        "SELECT id, username -- secret comment\n"
        "FROM users /* block secret */\n"
        "WHERE username = 'alice''s_token' AND active = 1 AND score > 42.5 AND blob_col = X'DEADBEEF'"
    )
    redacted = redact_sql(raw, max_length=200)
    assert "alice" not in redacted
    assert "secret" not in redacted
    assert "DEADBEEF" not in redacted
    assert "42.5" not in redacted
    assert "'?'" in redacted
    assert "X'?'" in redacted
    assert "\n" not in redacted

    long_sql = "SELECT " + ", ".join(f"col_{i}" for i in range(60)) + " FROM violations"
    truncated = redact_sql(long_sql, max_length=40)
    assert len(truncated) <= 40
    assert truncated.endswith("...")
    assert redact_sql(None) == ""
    with pytest.raises(ValueError, match="max_length"):
        redact_sql("SELECT 1", max_length=3)


def test_profiler_percentiles_and_bounded_max_samples():
    profiler = QueryProfiler(slow_threshold_ms=80.0, max_samples=100)
    for ms in range(1, 101):
        profiler.record("summary", float(ms))

    summary_stats = profiler.stats("summary")
    assert summary_stats is not None
    assert summary_stats["count"] == 100
    assert summary_stats["avg_ms"] == pytest.approx(50.5)
    assert summary_stats["p95_ms"] == pytest.approx(95.0)
    assert summary_stats["max_ms"] == pytest.approx(100.0)
    assert summary_stats["slow_count"] == 21  # 80..100 inclusive

    # Single-sample edge case
    profiler.record("single", 12.5)
    single_stats = profiler.stats("single")
    assert single_stats == {
        "count": 1,
        "avg_ms": 12.5,
        "p95_ms": 12.5,
        "max_ms": 12.5,
        "slow_count": 0,
    }
    assert profiler.stats("unknown") is None

    # Bounded max_samples keeps rolling window while preserving total count
    bounded = QueryProfiler(slow_threshold_ms=50.0, max_samples=5)
    for ms in [100.0, 200.0, 1.0, 2.0, 3.0, 4.0, 5.0]:
        bounded.record("rolling", ms)
    rolling_stats = bounded.stats("rolling")
    assert rolling_stats["count"] == 7
    assert rolling_stats["slow_count"] == 2
    assert rolling_stats["avg_ms"] == pytest.approx(3.0)
    assert rolling_stats["p95_ms"] == pytest.approx(5.0)
    assert rolling_stats["max_ms"] == pytest.approx(5.0)


def test_profiler_slow_query_threshold_capture_and_redaction():
    profiler = QueryProfiler(slow_threshold_ms=25.0, max_samples=50, max_slow_queries=3, max_sql_length=60)
    profiler.record("fast_q", 10.0, sql="SELECT * FROM users WHERE username = 'bob'")
    profiler.record("slow_1", 25.0, sql="SELECT * FROM users WHERE username = 'secret_user_1' AND id = 99")
    profiler.record("slow_2", 40.0, sql="SELECT * FROM violations WHERE details = '" + "x" * 100 + "'")
    profiler.record("slow_3", 60.0, sql="SELECT * FROM audit_log WHERE ip = '10.0.0.1'")
    profiler.record("slow_4", 80.0, sql="SELECT * FROM sessions WHERE session_id = 'tok-12345'")

    slow = profiler.slow_queries()
    # Bounded to max_slow_queries=3, newest first
    assert len(slow) == 3
    assert [entry["name"] for entry in slow] == ["slow_4", "slow_3", "slow_2"]
    assert all(entry["duration_ms"] >= 25.0 for entry in slow)
    assert all(len(entry["sql"]) <= 60 for entry in slow)
    assert "tok-12345" not in slow[0]["sql"]
    assert "10.0.0.1" not in slow[1]["sql"]
    assert slow[0]["ts"]

    # Limit parameter works
    assert len(profiler.slow_queries(limit=2)) == 2


def test_profiler_context_manager_and_decorator_usage():
    profiler = QueryProfiler(slow_threshold_ms=10.0, max_samples=50)

    # Named context manager via .profile() and __call__()
    with profiler.profile("ctx_profile", sql="SELECT * FROM users WHERE username = 'alice'"):
        time.sleep(0.015)

    with profiler("ctx_call", sql="SELECT 1"):
        pass

    # Bare context manager (including re-entrant nesting)
    with profiler:
        with profiler:
            pass

    # Bare decorator
    @profiler
    def fetch_value(x: int) -> int:
        return x * 2

    # Named decorator
    @profiler("named_fn", sql="SELECT * FROM violations WHERE id = 42")
    def slow_fn() -> str:
        time.sleep(0.015)
        return "ok"

    # Exception still records timing
    with pytest.raises(RuntimeError, match="boom"):
        with profiler.profile("failing_query", sql="SELECT * FROM broken"):
            raise RuntimeError("boom")

    assert fetch_value(21) == 42
    assert slow_fn() == "ok"

    all_stats = profiler.stats()
    assert isinstance(all_stats, dict)
    assert all_stats["ctx_profile"]["count"] == 1
    assert all_stats["ctx_profile"]["slow_count"] == 1
    assert all_stats["ctx_call"]["count"] == 1
    assert all_stats["default"]["count"] == 2
    assert all_stats["named_fn"]["count"] == 1
    assert all_stats["named_fn"]["slow_count"] == 1
    assert all_stats["failing_query"]["count"] == 1
    assert any(k.endswith("fetch_value") for k in all_stats)

    # Snapshot copy isolation and reset
    snap = profiler.snapshot()
    assert snap["slow_threshold_ms"] == 10.0
    assert snap["max_samples"] == 50
    snap["queries"]["ctx_profile"]["count"] = 999
    assert profiler.stats("ctx_profile")["count"] == 1

    profiler.reset()
    assert profiler.stats() == {}
    assert profiler.slow_queries() == []


def test_profiler_thread_safe_concurrent_recording():
    profiler = QueryProfiler(slow_threshold_ms=50.0, max_samples=500, max_slow_queries=200)
    num_threads = 8
    iterations = 150
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            barrier.wait()
            for i in range(iterations):
                duration = 60.0 if (i % 10 == 0) else 5.0
                profiler.record("shared_query", duration, sql=f"SELECT * FROM events WHERE id = {tid * 1000 + i}")
                if i % 25 == 0:
                    _ = profiler.stats("shared_query")
                    _ = profiler.slow_queries(limit=5)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert errors == []
    stats = profiler.stats("shared_query")
    assert stats is not None
    assert stats["count"] == num_threads * iterations
    assert stats["slow_count"] == num_threads * (iterations // 10)
    assert stats["max_ms"] == pytest.approx(60.0)
    assert len(profiler.slow_queries()) == num_threads * (iterations // 10)


def test_audit_standard_queries_on_real_database(tmp_path):
    db_path = tmp_path / "traffic.db"
    db = Database(db_path)
    try:
        db.create_user("admin", "hashed", "admin")
        db.log_violation("RED_LIGHT", lane_id="north")
        db.log_signal_event("north", "GREEN", previous_state="RED", reason="init", duration=8.0)
        db.log_lane_metrics({"north": 3}, {"north": "LIGHT"})
        db.log_upload(filename="clip.mp4", original_name="clip.mp4", frames=5, detections=1, violations=0)

        report = audit_standard_queries(db_path)
        assert isinstance(report, AuditReport)
        assert report.ok is True
        assert report.full_scan_queries == ()
        assert set(report.results.keys()) == {name for name, _, _ in STANDARD_QUERIES}
        for name, plan in report.results.items():
            assert plan.uses_full_scan is False, f"{name} unexpectedly did full scan: {plan.details}"

        # Staticmethod alias on QueryProfiler behaves identically
        report2 = QueryProfiler.audit_standard_queries(db_path)
        assert report2.ok is True
        assert report2.to_dict()["ok"] is True

        # Dropping an index causes audit_standard_queries to flag the regression
        with db._connect() as conn:
            conn.execute("DROP INDEX idx_uploads_ts")

        regressed = audit_standard_queries(db_path)
        assert regressed.ok is False
        assert "summary_uploads" in regressed.full_scan_queries
        assert regressed.results["summary_uploads"].uses_full_scan is True
        assert "uploads" in regressed.results["summary_uploads"].full_scan_tables
    finally:
        db.close()


def test_audit_standard_queries_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        audit_standard_queries(tmp_path / "does_not_exist.db")


def test_profiler_validation_errors():
    with pytest.raises(ValueError, match="slow_threshold_ms"):
        QueryProfiler(slow_threshold_ms=-1.0)
    with pytest.raises(ValueError, match="max_samples"):
        QueryProfiler(max_samples=0)
    with pytest.raises(ValueError, match="max_slow_queries"):
        QueryProfiler(max_slow_queries=0)
    with pytest.raises(ValueError, match="max_sql_length"):
        QueryProfiler(max_sql_length=2)

    profiler = QueryProfiler()
    with pytest.raises(ValueError, match="non-empty"):
        profiler.record("", 1.0)
    with pytest.raises(ValueError, match="duration_ms"):
        profiler.record("q", -0.5)
    with pytest.raises(TypeError):
        profiler(123)  # type: ignore[arg-type]
