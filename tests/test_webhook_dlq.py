"""Deterministic unit tests for core.webhook_dlq.WebhookDLQ."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.webhook_dlq import WebhookDLQ


def _make_dlq(tmp_path: Path, **kwargs) -> WebhookDLQ:
    return WebhookDLQ(tmp_path / "webhook_dlq.db", **kwargs)


def test_wal_mode_and_initial_stats(tmp_path: Path) -> None:
    db_file = tmp_path / "dlq.db"
    with WebhookDLQ(db_file) as dlq:
        assert dlq.stats() == {"pending": 0, "succeeded": 0, "dead": 0}
        with sqlite3.connect(db_file) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"


def test_enqueue_and_list_entries(tmp_path: Path) -> None:
    with _make_dlq(tmp_path, max_replay_attempts=4) as dlq:
        e1 = dlq.enqueue(
            "del-1",
            "ep-1",
            "https://example.test/hook-1",
            "violation.detected",
            {"lane": "north", "confidence": 0.92},
            error="timeout",
            status_code=504,
            now=1000.0,
        )
        e2 = dlq.enqueue(
            "del-2",
            "ep-2",
            "https://example.test/hook-2",
            "signal.changed",
            {"lane": "south", "state": "GREEN"},
            error="connection reset",
            status_code=None,
            now=1005.0,
        )

        assert e1["id"] < e2["id"]
        assert e1["delivery_id"] == "del-1"
        assert e1["endpoint_id"] == "ep-1"
        assert e1["url"] == "https://example.test/hook-1"
        assert e1["event_type"] == "violation.detected"
        assert json.loads(e1["payload_json"]) == {"lane": "north", "confidence": 0.92}
        assert e1["payload"] == {"lane": "north", "confidence": 0.92}
        assert e1["last_error"] == "timeout"
        assert e1["status_code"] == 504
        assert e1["attempts"] == 0
        assert e1["max_attempts"] == 4
        assert e1["status"] == "pending"
        assert e1["created_at"] == 1000.0
        assert e1["updated_at"] == 1000.0
        assert e1["next_retry_at"] == 1000.0

        entries = dlq.list_entries(status="pending", limit=10)
        assert [e["delivery_id"] for e in entries] == ["del-1", "del-2"]

        limited = dlq.list_entries(status="pending", limit=1)
        assert [e["delivery_id"] for e in limited] == ["del-1"]
        assert dlq.list_entries(status="succeeded") == []
        assert dlq.list_entries(status="dead") == []
        assert dlq.stats() == {"pending": 2, "succeeded": 0, "dead": 0}


def test_replay_batch_success(tmp_path: Path) -> None:
    with _make_dlq(tmp_path) as dlq:
        dlq.enqueue(
            "del-ok",
            "ep-1",
            "https://example.test/hook",
            "violation.detected",
            {"id": 42},
            error="503 Service Unavailable",
            status_code=503,
            now=1000.0,
        )

        received: list[str] = []

        def sender(entry: dict) -> tuple[bool, int | None, str | None]:
            received.append(entry["delivery_id"])
            return True, 200, None

        result = dlq.replay_batch(sender, limit=20, now=1010.0)
        assert result == {"processed": 1, "succeeded": 1, "rescheduled": 0, "dead": 0}
        assert received == ["del-ok"]

        assert dlq.list_entries(status="pending") == []
        succeeded = dlq.list_entries(status="succeeded")
        assert len(succeeded) == 1
        assert succeeded[0]["attempts"] == 1
        assert succeeded[0]["status"] == "succeeded"
        assert succeeded[0]["status_code"] == 200
        assert succeeded[0]["last_error"] == ""
        assert succeeded[0]["updated_at"] == 1010.0
        assert dlq.stats() == {"pending": 0, "succeeded": 1, "dead": 0}


def test_replay_batch_failure_backoff_and_future_skip(tmp_path: Path) -> None:
    with _make_dlq(
        tmp_path,
        max_replay_attempts=4,
        base_backoff_seconds=10.0,
        max_backoff_seconds=35.0,
    ) as dlq:
        dlq.enqueue(
            "del-retry",
            "ep-1",
            "https://example.test/hook",
            "violation.detected",
            {"seq": 1},
            error="initial failure",
            status_code=500,
            now=1000.0,
        )

        def fail_sender(entry: dict) -> tuple[bool, int | None, str | None]:
            return False, 502, "bad gateway"

        # Attempt 1 at t=1000 -> backoff = 10 * 2^0 = 10s -> next_retry_at = 1010
        r1 = dlq.replay_batch(fail_sender, now=1000.0)
        assert r1 == {"processed": 1, "succeeded": 0, "rescheduled": 1, "dead": 0}
        entry = dlq.list_entries(status="pending")[0]
        assert entry["attempts"] == 1
        assert entry["status_code"] == 502
        assert entry["last_error"] == "bad gateway"
        assert entry["next_retry_at"] == 1010.0

        # Before next_retry_at (t=1009.9) -> skipped
        skipped = dlq.replay_batch(fail_sender, now=1009.9)
        assert skipped == {"processed": 0, "succeeded": 0, "rescheduled": 0, "dead": 0}

        # Attempt 2 at t=1010 -> backoff = 10 * 2^1 = 20s -> next_retry_at = 1030
        r2 = dlq.replay_batch(fail_sender, now=1010.0)
        assert r2 == {"processed": 1, "succeeded": 0, "rescheduled": 1, "dead": 0}
        entry = dlq.list_entries(status="pending")[0]
        assert entry["attempts"] == 2
        assert entry["next_retry_at"] == 1030.0

        # Attempt 3 at t=1030 -> backoff = min(35, 10 * 2^2=40) = 35s -> next_retry_at = 1065
        r3 = dlq.replay_batch(fail_sender, now=1030.0)
        assert r3 == {"processed": 1, "succeeded": 0, "rescheduled": 1, "dead": 0}
        entry = dlq.list_entries(status="pending")[0]
        assert entry["attempts"] == 3
        assert entry["next_retry_at"] == 1065.0

        # Attempt 4 at t=1065 -> reaches max_attempts=4 -> dead
        r4 = dlq.replay_batch(fail_sender, now=1065.0)
        assert r4 == {"processed": 1, "succeeded": 0, "rescheduled": 0, "dead": 1}
        assert dlq.list_entries(status="pending") == []
        dead = dlq.list_entries(status="dead")
        assert len(dead) == 1
        assert dead[0]["attempts"] == 4
        assert dead[0]["status"] == "dead"
        assert dlq.stats() == {"pending": 0, "succeeded": 0, "dead": 1}


def test_replay_batch_handles_sender_exception(tmp_path: Path) -> None:
    with _make_dlq(tmp_path, max_replay_attempts=2, base_backoff_seconds=5.0) as dlq:
        dlq.enqueue(
            "del-exc",
            "ep-1",
            "https://example.test/hook",
            "system.alert",
            {"msg": "boom"},
            now=2000.0,
        )

        def exploding_sender(entry: dict) -> tuple[bool, int | None, str | None]:
            raise RuntimeError("network unreachable")

        r1 = dlq.replay_batch(exploding_sender, now=2000.0)
        assert r1 == {"processed": 1, "succeeded": 0, "rescheduled": 1, "dead": 0}
        entry = dlq.list_entries(status="pending")[0]
        assert "RuntimeError: network unreachable" in entry["last_error"]
        assert entry["status_code"] is None

        r2 = dlq.replay_batch(exploding_sender, now=2005.0)
        assert r2 == {"processed": 1, "succeeded": 0, "rescheduled": 0, "dead": 1}
        assert dlq.stats() == {"pending": 0, "succeeded": 0, "dead": 1}


def test_future_next_retry_at_entry_is_skipped(tmp_path: Path) -> None:
    with _make_dlq(tmp_path) as dlq:
        dlq.enqueue(
            "del-due",
            "ep-1",
            "https://example.test/hook",
            "event.a",
            {"a": 1},
            now=1000.0,
            next_retry_at=1000.0,
        )
        dlq.enqueue(
            "del-future",
            "ep-1",
            "https://example.test/hook",
            "event.b",
            {"b": 2},
            now=1000.0,
            next_retry_at=2000.0,
        )

        seen: list[str] = []

        def sender(entry: dict) -> tuple[bool, int | None, str | None]:
            seen.append(entry["delivery_id"])
            return True, 204, None

        r1 = dlq.replay_batch(sender, now=1500.0)
        assert r1 == {"processed": 1, "succeeded": 1, "rescheduled": 0, "dead": 0}
        assert seen == ["del-due"]
        assert dlq.stats() == {"pending": 1, "succeeded": 1, "dead": 0}

        r2 = dlq.replay_batch(sender, now=2000.0)
        assert r2 == {"processed": 1, "succeeded": 1, "rescheduled": 0, "dead": 0}
        assert seen == ["del-due", "del-future"]
        assert dlq.stats() == {"pending": 0, "succeeded": 2, "dead": 0}


def test_purge_respects_age_and_statuses(tmp_path: Path) -> None:
    with _make_dlq(tmp_path, max_replay_attempts=1) as dlq:
        # 1. Old succeeded entry (updated_at = 1000)
        dlq.enqueue("del-old-ok", "ep-1", "https://example.test/1", "e", {}, now=1000.0)
        dlq.replay_batch(lambda _: (True, 200, None), now=1000.0)

        # 2. Old dead entry (updated_at = 1000)
        dlq.enqueue("del-old-dead", "ep-1", "https://example.test/2", "e", {}, now=1000.0)
        dlq.replay_batch(lambda _: (False, 500, "err"), now=1000.0)

        # 3. Old pending entry (updated_at = 1000) - should NOT be purged by default
        dlq.enqueue("del-old-pending", "ep-1", "https://example.test/3", "e", {}, now=1000.0)

        # 4. Recent succeeded entry (updated_at = 1950)
        dlq.enqueue("del-new-ok", "ep-1", "https://example.test/4", "e", {}, now=1950.0)
        dlq.replay_batch(
            lambda e: (True, 200, None) if e["delivery_id"] == "del-new-ok" else (False, 500, "x"),
            limit=10,
            now=1950.0,
        )
        # Note: del-old-pending was also processed at 1950 and became dead (updated_at=1950).
        # Add a fresh pending entry at t=1000 with future retry so it stays pending at updated_at=1000.
        dlq.enqueue(
            "del-kept-pending",
            "ep-1",
            "https://example.test/5",
            "e",
            {},
            now=1000.0,
            next_retry_at=5000.0,
        )

        # At now=2000 with older_than_seconds=500 -> cutoff=1500.
        # Eligible for purge: del-old-ok (succeeded, 1000) and del-old-dead (dead, 1000).
        # Not eligible: del-kept-pending (pending, 1000), del-new-ok (succeeded, 1950),
        # del-old-pending (dead, 1950).
        purged = dlq.purge(older_than_seconds=500.0, now=2000.0)
        assert purged == 2
        assert dlq.stats() == {"pending": 1, "succeeded": 1, "dead": 1}

        # Explicitly purging pending older than 500s removes del-kept-pending
        purged_pending = dlq.purge(
            older_than_seconds=500.0,
            statuses=("pending",),
            now=2000.0,
        )
        assert purged_pending == 1
        assert dlq.stats() == {"pending": 0, "succeeded": 1, "dead": 1}


def test_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        WebhookDLQ(tmp_path / "bad.db", max_replay_attempts=0)

    with _make_dlq(tmp_path) as dlq:
        with pytest.raises(ValueError):
            dlq.list_entries(status="invalid")
        with pytest.raises(ValueError):
            dlq.list_entries(limit=-1)
        with pytest.raises(ValueError):
            dlq.replay_batch(lambda _: (True, 200, None), limit=-1)
        with pytest.raises(ValueError):
            dlq.purge(older_than_seconds=-1)
        with pytest.raises(ValueError):
            dlq.purge(older_than_seconds=10, statuses=("bogus",))


def test_concurrent_access_safety(tmp_path: Path) -> None:
    total_items = 60
    with _make_dlq(tmp_path, max_replay_attempts=3) as dlq:
        # Concurrently enqueue from multiple threads
        def enqueue_worker(idx: int) -> None:
            dlq.enqueue(
                f"del-{idx}",
                f"ep-{idx % 4}",
                f"https://example.test/hook/{idx}",
                "traffic.metric",
                {"index": idx},
                error="503",
                status_code=503,
                now=1000.0 + idx,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(enqueue_worker, range(total_items)))

        assert dlq.stats() == {"pending": total_items, "succeeded": 0, "dead": 0}

        # Concurrently replay and read stats/list_entries without duplicate deliveries
        seen_lock = threading.Lock()
        seen_ids: list[str] = []

        def sender(entry: dict) -> tuple[bool, int | None, str | None]:
            with seen_lock:
                seen_ids.append(entry["delivery_id"])
            return True, 200, None

        def replay_worker(_: int) -> dict[str, int]:
            # Interleave reads and replay
            _ = dlq.stats()
            _ = dlq.list_entries(status="pending", limit=10)
            return dlq.replay_batch(sender, limit=10, now=5000.0)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(replay_worker, range(12)))

        assert sum(r["processed"] for r in results) == total_items
        assert sum(r["succeeded"] for r in results) == total_items
        assert len(seen_ids) == total_items
        assert len(set(seen_ids)) == total_items
        assert dlq.stats() == {"pending": 0, "succeeded": total_items, "dead": 0}


def test_edge_cases_limits_datetime_and_string_payloads(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 5, 0, tzinfo=timezone.utc)
    with _make_dlq(tmp_path) as dlq:
        e_json = dlq.enqueue(
            "del-json-str",
            "ep-1",
            "https://example.test/1",
            "event.json",
            '{"raw": true}',
            now=t0,
        )
        e_plain = dlq.enqueue(
            "del-plain-str",
            "ep-1",
            "https://example.test/2",
            "event.plain",
            "plain-text-body",
            now=t0,
        )
        assert e_json["payload"] == {"raw": True}
        assert e_plain["payload"] == "plain-text-body"
        assert dlq.list_entries(limit=0) == []

        # limit=0 in replay_batch does not invoke sender_fn
        called = False

        def noop_sender(entry: dict) -> tuple[bool, int | None, str | None]:
            nonlocal called
            called = True
            return True, 200, None

        assert dlq.replay_batch(noop_sender, limit=0, now=t0) == {
            "processed": 0,
            "succeeded": 0,
            "rescheduled": 0,
            "dead": 0,
        }
        assert not called

        # limit=1 replays only the earliest entry
        res = dlq.replay_batch(lambda _: (True, 200, None), limit=1, now=t0)
        assert res == {"processed": 1, "succeeded": 1, "rescheduled": 0, "dead": 0}
        assert len(dlq.list_entries(status=None, limit=10)) == 2

        # Empty statuses in purge deletes nothing
        assert dlq.purge(older_than_seconds=0, statuses=(), now=t1) == 0
        # Purge with datetime now removes the succeeded entry aged 300s
        assert dlq.purge(older_than_seconds=60, now=t1) == 1
        assert dlq.stats() == {"pending": 1, "succeeded": 0, "dead": 0}
