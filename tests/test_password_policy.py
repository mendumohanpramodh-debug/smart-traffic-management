"""Deterministic unit tests for core.password_policy."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.password_policy import (
    DEFAULT_COMMON_PASSWORDS,
    LockoutConfig,
    LoginLockoutTracker,
    PasswordPolicy,
    PasswordValidationResult,
    validate_password,
)


class TestPasswordPolicyValidation:
    def test_strong_password_passes(self) -> None:
        result = validate_password("Tr@fficSignal2026!Secure")
        assert isinstance(result, PasswordValidationResult)
        assert result.valid is True
        assert result.errors == ()
        assert result.score >= 75
        assert result.strength in {"strong", "very_strong"}

        payload = result.to_dict()
        assert payload == {
            "valid": True,
            "errors": [],
            "score": result.score,
            "strength": result.strength,
        }

    def test_weak_password_collects_multiple_errors(self) -> None:
        result = validate_password("short")
        assert result.valid is False
        assert any("at least 12" in err for err in result.errors)
        assert any("uppercase" in err for err in result.errors)
        assert any("digit" in err for err in result.errors)
        assert result.score < 50
        assert result.strength in {"very_weak", "weak"}

    def test_empty_password(self) -> None:
        result = validate_password("")
        assert result.valid is False
        assert result.score == 0
        assert result.strength == "very_weak"

    def test_non_string_password_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            validate_password(None)  # type: ignore[arg-type]

    def test_boundary_lengths(self) -> None:
        policy = PasswordPolicy(min_length=12, max_length=20)

        # min_length - 1 -> invalid
        too_short = validate_password("Ab1cdefghij", policy=policy)
        assert too_short.valid is False
        assert any("at least 12" in err for err in too_short.errors)

        # exact min_length -> valid
        at_min = validate_password("Ab1cdefghijk", policy=policy)
        assert at_min.valid is True

        # exact max_length -> valid
        at_max = validate_password("Ab1cdefghijk23456789", policy=policy)
        assert len("Ab1cdefghijk23456789") == 20
        assert at_max.valid is True

        # max_length + 1 -> invalid
        too_long = validate_password("Ab1cdefghijk234567890", policy=policy)
        assert too_long.valid is False
        assert any("at most 20" in err for err in too_long.errors)

    def test_spaces_and_unicode_passphrase_allowed(self) -> None:
        result = validate_password("Correct Horse Battery 42")
        assert result.valid is True
        assert result.score >= 75

    def test_symbol_requirement_optional_by_default_and_enforced_when_enabled(self) -> None:
        default_result = validate_password("TrafficAlpha2026")
        assert default_result.valid is True

        strict_policy = PasswordPolicy(require_symbol=True)
        missing_symbol = validate_password("TrafficAlpha2026", policy=strict_policy)
        assert missing_symbol.valid is False
        assert any("symbol" in err for err in missing_symbol.errors)

        with_symbol = validate_password("TrafficAlpha2026!", policy=strict_policy)
        assert with_symbol.valid is True

    def test_blocklist_rejection_case_insensitive_and_padded(self) -> None:
        assert "password1234" in DEFAULT_COMMON_PASSWORDS

        exact = validate_password("Password1234")
        assert exact.valid is False
        assert any("blocklist" in err for err in exact.errors)
        assert exact.score <= 10
        assert exact.strength == "very_weak"

        padded = validate_password("  PASSWORD1234  ")
        assert padded.valid is False
        assert any("blocklist" in err for err in padded.errors)

        custom_policy = PasswordPolicy(blocklist=["CitySignal2026"])
        custom = validate_password("citysignal2026A1", policy=custom_policy)
        assert custom.valid is True
        blocked = validate_password("CITYSIGNAL2026", policy=custom_policy)
        assert blocked.valid is False
        assert any("blocklist" in err for err in blocked.errors)

    def test_repeated_character_runs(self) -> None:
        # 3 consecutive identical chars allowed by default (max_repeated_chars=3)
        ok = validate_password("SignalAAA2026x")
        assert ok.valid is True

        # 4 consecutive identical chars rejected
        bad = validate_password("SignalAAAA2026x")
        assert bad.valid is False
        assert any("consecutive identical" in err for err in bad.errors)

        # Disabled when max_repeated_chars=0
        relaxed = PasswordPolicy(max_repeated_chars=0)
        assert validate_password("SignalAAAA2026x", policy=relaxed).valid is True

    def test_username_substring_rejection(self) -> None:
        rejected = validate_password("MyAlice2026!Pass", username="alice")
        assert rejected.valid is False
        assert any("username" in err for err in rejected.errors)

        # Case-insensitive email local-part check
        email_rejected = validate_password(
            "TrafficOperator99", username="Operator@city.gov"
        )
        assert email_rejected.valid is False
        assert any("username" in err for err in email_rejected.errors)

        # Can be disabled via policy
        allow_user = PasswordPolicy(reject_username_substring=False)
        assert (
            validate_password(
                "MyAlice2026!Pass", username="alice", policy=allow_user
            ).valid
            is True
        )

        # Very short (<3 char) usernames do not cause false positives
        assert validate_password("TrafficAlpha2026", username="al").valid is True

    def test_policy_config_validation_errors(self) -> None:
        with pytest.raises(ValueError):
            PasswordPolicy(min_length=0)
        with pytest.raises(ValueError):
            PasswordPolicy(min_length=16, max_length=12)
        with pytest.raises(ValueError):
            PasswordPolicy(max_repeated_chars=1)
        with pytest.raises(ValueError):
            PasswordPolicy(max_repeated_chars=-2)


class TestLoginLockoutTracker:
    def test_lockout_config_validation(self) -> None:
        with pytest.raises(ValueError):
            LockoutConfig(max_attempts=0)
        with pytest.raises(ValueError):
            LockoutConfig(base_lockout_s=0)
        with pytest.raises(ValueError):
            LockoutConfig(base_lockout_s=120.0, max_lockout_s=60.0)
        with pytest.raises(ValueError):
            LockoutConfig(backoff_factor=0.5)
        with pytest.raises(ValueError):
            LockoutConfig(window_s=0)

    def test_progressive_exponential_backoff_and_cap(self) -> None:
        config = LockoutConfig(
            max_attempts=3,
            base_lockout_s=60.0,
            max_lockout_s=200.0,
            backoff_factor=2.0,
            window_s=900.0,
        )
        tracker = LoginLockoutTracker(config=config)

        # Unknown key is not locked
        assert tracker.is_locked("alice", now=0.0) == (False, 0.0)

        # Cycle 1: 3 failures -> 60s lockout
        r1 = tracker.record_failure("alice", now=0.0)
        assert r1["locked"] is False
        assert r1["attempts"] == 1
        assert r1["remaining_attempts"] == 2

        r2 = tracker.record_failure("alice", now=1.0)
        assert r2["locked"] is False
        assert r2["attempts"] == 2
        assert r2["remaining_attempts"] == 1

        r3 = tracker.record_failure("alice", now=2.0)
        assert r3["locked"] is True
        assert r3["retry_after_s"] == pytest.approx(60.0)
        assert r3["lockout_count"] == 1
        assert r3["locked_until"] == pytest.approx(62.0)
        assert tracker.is_locked("alice", now=12.0) == (True, pytest.approx(50.0))

        # Failure while already locked does NOT escalate lockout_count or extend lock
        during = tracker.record_failure("alice", now=20.0)
        assert during["locked"] is True
        assert during["lockout_count"] == 1
        assert during["retry_after_s"] == pytest.approx(42.0)

        # Lockout expires at t=62.0
        assert tracker.is_locked("alice", now=62.0) == (False, 0.0)

        # Cycle 2: 3 more failures within window -> 120s lockout
        tracker.record_failure("alice", now=63.0)
        tracker.record_failure("alice", now=64.0)
        c2 = tracker.record_failure("alice", now=65.0)
        assert c2["locked"] is True
        assert c2["lockout_count"] == 2
        assert c2["retry_after_s"] == pytest.approx(120.0)
        assert c2["locked_until"] == pytest.approx(185.0)

        # Cycle 3: 3 more failures -> capped at max_lockout_s=200.0 (instead of 240s)
        tracker.record_failure("alice", now=186.0)
        tracker.record_failure("alice", now=187.0)
        c3 = tracker.record_failure("alice", now=188.0)
        assert c3["locked"] is True
        assert c3["lockout_count"] == 3
        assert c3["retry_after_s"] == pytest.approx(200.0)

    def test_sliding_window_expiry_resets_attempts_and_backoff(self) -> None:
        config = LockoutConfig(
            max_attempts=3,
            base_lockout_s=30.0,
            max_lockout_s=300.0,
            backoff_factor=2.0,
            window_s=100.0,
        )
        tracker = LoginLockoutTracker(config=config)

        # 2 failures at t=10, 20
        tracker.record_failure("bob", now=10.0)
        tracker.record_failure("bob", now=20.0)

        # After window_s=100 expires (t=125), prior failures have aged out
        res = tracker.record_failure("bob", now=125.0)
        assert res["locked"] is False
        assert res["attempts"] == 1
        assert res["remaining_attempts"] == 2

        # Trigger lockout at t=127 (locked until t=157, lockout_count=1)
        tracker.record_failure("bob", now=126.0)
        locked = tracker.record_failure("bob", now=127.0)
        assert locked["locked"] is True
        assert locked["lockout_count"] == 1
        assert locked["retry_after_s"] == pytest.approx(30.0)

        # Wait past locked_until (157) + window_s (100) => t=260; backoff resets to cycle 1
        tracker.record_failure("bob", now=260.0)
        tracker.record_failure("bob", now=261.0)
        fresh_lock = tracker.record_failure("bob", now=262.0)
        assert fresh_lock["locked"] is True
        assert fresh_lock["lockout_count"] == 1
        assert fresh_lock["retry_after_s"] == pytest.approx(30.0)

    def test_record_success_and_reset_clear_state_and_keys_are_isolated(self) -> None:
        config = LockoutConfig(max_attempts=2, base_lockout_s=60.0)
        tracker = LoginLockoutTracker(config=config)

        tracker.record_failure("alice", now=10.0)
        tracker.record_failure("alice", now=11.0)
        tracker.record_failure("charlie", now=11.0)

        assert tracker.is_locked("alice", now=12.0)[0] is True
        assert tracker.is_locked("charlie", now=12.0)[0] is False

        # Success clears alice without affecting charlie
        tracker.record_success("alice")
        assert tracker.is_locked("alice", now=12.0) == (False, 0.0)
        next_alice = tracker.record_failure("alice", now=13.0)
        assert next_alice["locked"] is False
        assert next_alice["attempts"] == 1
        assert next_alice["lockout_count"] == 0

        # Charlie's 2nd failure locks charlie, then reset clears charlie
        c_lock = tracker.record_failure("charlie", now=14.0)
        assert c_lock["locked"] is True
        tracker.reset("charlie")
        assert tracker.is_locked("charlie", now=15.0) == (False, 0.0)

        # Resetting an unknown key is a safe no-op
        tracker.reset("nonexistent")

    def test_thread_safety_under_concurrent_failures(self) -> None:
        config = LockoutConfig(
            max_attempts=20,
            base_lockout_s=60.0,
            max_lockout_s=3600.0,
            backoff_factor=2.0,
            window_s=900.0,
        )
        tracker = LoginLockoutTracker(config=config)
        barrier = threading.Barrier(8)

        def worker(worker_id: int) -> list[dict[str, object]]:
            barrier.wait()
            results = []
            for step in range(5):
                results.append(
                    tracker.record_failure("shared-user", now=100.0 + worker_id * 0.01 + step * 0.001)
                )
            return results

        with ThreadPoolExecutor(max_workers=8) as pool:
            all_results = [
                item for batch in pool.map(worker, range(8)) for item in batch
            ]

        assert len(all_results) == 40
        locked_results = [r for r in all_results if r["locked"]]
        unlocked_results = [r for r in all_results if not r["locked"]]

        # Exactly 19 unlocked attempts before the 20th triggers lockout
        assert len(unlocked_results) == 19
        assert len(locked_results) == 21
        assert all(r["lockout_count"] == 1 for r in locked_results)
        assert tracker.is_locked("shared-user", now=105.0)[0] is True
