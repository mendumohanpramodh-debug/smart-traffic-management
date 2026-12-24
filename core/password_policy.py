"""NIST SP 800-63B aligned password policy validator and adaptive login lockout tracker.

This module is intentionally standalone and uses only the Python standard library so
that it can be imported and tested without external runtime dependencies.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterable

DEFAULT_COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "000000",
        "00000000",
        "111111",
        "11111111",
        "123123",
        "12341234",
        "123456",
        "1234567",
        "12345678",
        "123456789",
        "1234567890",
        "123456789012",
        "1q2w3e4r",
        "1q2w3e4r5t6y",
        "1qaz2wsx",
        "654321",
        "abc123",
        "access",
        "admin",
        "admin123",
        "admin1234",
        "admin123456",
        "admin1234567",
        "administrator",
        "ashley",
        "bailey",
        "baseball",
        "batman",
        "changeme",
        "changeme123",
        "changeme1234",
        "changeme!123",
        "charlie",
        "computer",
        "corvette",
        "default",
        "default12345",
        "dragon",
        "football",
        "freedom",
        "guest",
        "hello123",
        "hello1234567",
        "iloveyou",
        "jessica",
        "letmein",
        "letmein123",
        "letmein12345",
        "login",
        "master",
        "michael",
        "monkey",
        "mustang",
        "operator1234",
        "p@ssw0rd",
        "p@ssword",
        "p@ssword1234",
        "passw0rd",
        "passw0rd1234",
        "password",
        "password1",
        "password123",
        "password1234",
        "password123!",
        "princess",
        "qazwsx",
        "qwerty",
        "qwerty123",
        "qwerty123456",
        "qwertyuiop",
        "root",
        "secret",
        "secret123",
        "secret123456",
        "shadow",
        "smarttraffic",
        "starwars",
        "sunshine",
        "superman",
        "test",
        "test1234",
        "testing12345",
        "toor",
        "traffic",
        "traffic123",
        "traffic12345",
        "trustno1",
        "welcome",
        "welcome1",
        "welcome123",
        "welcome12345",
        "whatever",
        "zaq12wsx",
    }
)


@dataclass(frozen=True)
class PasswordPolicy:
    """Configurable NIST SP 800-63B aligned password policy."""

    min_length: int = 12
    max_length: int = 128
    require_upper: bool = True
    require_lower: bool = True
    require_digit: bool = True
    require_symbol: bool = False
    reject_username_substring: bool = True
    blocklist: Iterable[str] = DEFAULT_COMMON_PASSWORDS
    max_repeated_chars: int = 3

    def __post_init__(self) -> None:
        if isinstance(self.min_length, bool) or self.min_length < 1:
            raise ValueError("min_length must be an integer >= 1")
        if isinstance(self.max_length, bool) or self.max_length < self.min_length:
            raise ValueError("max_length must be >= min_length")
        if isinstance(self.max_repeated_chars, bool) or (
            self.max_repeated_chars != 0 and self.max_repeated_chars < 2
        ):
            raise ValueError("max_repeated_chars must be 0 (disabled) or >= 2")

        normalized = frozenset(
            entry.strip().lower()
            for entry in self.blocklist
            if isinstance(entry, str) and entry.strip()
        )
        object.__setattr__(self, "blocklist", normalized)


@dataclass(frozen=True)
class PasswordValidationResult:
    """Result of validating a password against a :class:`PasswordPolicy`."""

    valid: bool
    errors: tuple[str, ...]
    score: int
    strength: str

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "errors": list(self.errors),
            "score": self.score,
            "strength": self.strength,
        }


def _has_repeated_run(password: str, max_run: int) -> bool:
    """Return True if ``password`` contains > ``max_run`` identical consecutive chars."""
    if max_run <= 0 or len(password) <= max_run:
        return False
    run_len = 1
    prev = password[0]
    for ch in password[1:]:
        if ch == prev:
            run_len += 1
            if run_len > max_run:
                return True
        else:
            prev = ch
            run_len = 1
    return False


def _username_tokens(username: str | None) -> tuple[str, ...]:
    """Extract normalized username tokens (>= 3 chars) to check against passwords."""
    if not username or not isinstance(username, str):
        return ()
    cleaned = username.strip().lower()
    if not cleaned:
        return ()
    tokens: list[str] = []
    if len(cleaned) >= 3:
        tokens.append(cleaned)
    if "@" in cleaned:
        local_part = cleaned.split("@", 1)[0].strip()
        if len(local_part) >= 3 and local_part not in tokens:
            tokens.append(local_part)
    return tuple(tokens)


def _score_to_strength(score: int) -> str:
    if score < 25:
        return "very_weak"
    if score < 50:
        return "weak"
    if score < 75:
        return "fair"
    if score < 90:
        return "strong"
    return "very_strong"


def _compute_score(
    password: str,
    *,
    in_blocklist: bool,
    has_repeated: bool,
    contains_username: bool,
    too_short: bool,
    too_long: bool,
) -> int:
    """Compute a deterministic 0..100 password strength score."""
    if not password:
        return 0

    length = len(password)
    has_upper = any(c.isupper() for c in password)
    has_lower = any(c.islower() for c in password)
    has_digit = any(c.isdigit() for c in password)
    has_symbol = any(not c.isalnum() and not c.isspace() for c in password)
    has_space = any(c.isspace() for c in password)

    # Length contribution (up to 45 points)
    score = min(length * 3, 45)

    # Character class diversity (up to 35 points)
    classes = sum((has_upper, has_lower, has_digit, has_symbol))
    score += classes * 8
    if has_space and length >= 14:
        score += 3

    # Unique character variety (up to 20 points)
    unique_ratio = len(set(password)) / length
    score += int(round(unique_ratio * 20))

    # Penalties
    if has_repeated:
        score -= 20
    if contains_username:
        score -= 25
    if too_short:
        score = min(score, 40)
    if too_long:
        score -= 15
    if in_blocklist:
        score = min(score, 10)

    return max(0, min(100, score))


def validate_password(
    password: str,
    *,
    username: str | None = None,
    policy: PasswordPolicy | None = None,
) -> PasswordValidationResult:
    """Validate ``password`` against NIST SP 800-63B aligned ``policy`` rules."""
    if not isinstance(password, str):
        raise TypeError("password must be a str")

    active_policy = policy if policy is not None else PasswordPolicy()
    errors: list[str] = []

    length = len(password)
    too_short = length < active_policy.min_length
    too_long = length > active_policy.max_length

    if too_short:
        errors.append(
            f"Password must be at least {active_policy.min_length} characters long"
        )
    if too_long:
        errors.append(
            f"Password must be at most {active_policy.max_length} characters long"
        )

    if active_policy.require_upper and not any(c.isupper() for c in password):
        errors.append("Password must include at least one uppercase letter")
    if active_policy.require_lower and not any(c.islower() for c in password):
        errors.append("Password must include at least one lowercase letter")
    if active_policy.require_digit and not any(c.isdigit() for c in password):
        errors.append("Password must include at least one digit")
    if active_policy.require_symbol and not any(
        not c.isalnum() and not c.isspace() for c in password
    ):
        errors.append("Password must include at least one symbol")

    lowered = password.lower()
    in_blocklist = (
        lowered in active_policy.blocklist
        or lowered.strip() in active_policy.blocklist
    )
    if in_blocklist:
        errors.append("Password is too common or appears on the breached password blocklist")

    has_repeated = _has_repeated_run(password, active_policy.max_repeated_chars)
    if has_repeated:
        errors.append(
            f"Password must not contain more than {active_policy.max_repeated_chars} "
            "consecutive identical characters"
        )

    contains_username = False
    if active_policy.reject_username_substring:
        for token in _username_tokens(username):
            if token in lowered:
                contains_username = True
                errors.append("Password must not contain the username")
                break

    score = _compute_score(
        password,
        in_blocklist=in_blocklist,
        has_repeated=has_repeated,
        contains_username=contains_username,
        too_short=too_short,
        too_long=too_long,
    )
    strength = _score_to_strength(score)

    return PasswordValidationResult(
        valid=len(errors) == 0,
        errors=tuple(errors),
        score=score,
        strength=strength,
    )


@dataclass(frozen=True)
class LockoutConfig:
    """Configuration for adaptive login lockout with exponential backoff."""

    max_attempts: int = 5
    base_lockout_s: float = 60.0
    max_lockout_s: float = 3600.0
    backoff_factor: float = 2.0
    window_s: float = 900.0

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or self.max_attempts < 1:
            raise ValueError("max_attempts must be an integer >= 1")
        if self.base_lockout_s <= 0:
            raise ValueError("base_lockout_s must be > 0")
        if self.max_lockout_s < self.base_lockout_s:
            raise ValueError("max_lockout_s must be >= base_lockout_s")
        if self.backoff_factor < 1.0:
            raise ValueError("backoff_factor must be >= 1.0")
        if self.window_s <= 0:
            raise ValueError("window_s must be > 0")


@dataclass
class _AccountLockoutState:
    failures: deque[float] = field(default_factory=deque)
    locked_until: float | None = None
    lockout_count: int = 0


class LoginLockoutTracker:
    """Thread-safe adaptive login lockout tracker with exponential backoff.

    Consecutive lockout cycles increase the lockout duration exponentially:
    ``min(base_lockout_s * (backoff_factor ** (lockout_count - 1)), max_lockout_s)``.
    Passing an explicit ``now`` timestamp allows deterministic testing without sleeps.
    """

    def __init__(
        self,
        config: LockoutConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config if config is not None else LockoutConfig()
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._states: dict[str, _AccountLockoutState] = {}

    def _resolve_now(self, now: float | None) -> float:
        return float(now) if now is not None else float(self._clock())

    def _prune_state(self, state: _AccountLockoutState, current_now: float) -> None:
        cutoff = current_now - self.config.window_s
        while state.failures and state.failures[0] <= cutoff:
            state.failures.popleft()

        if state.locked_until is not None and current_now >= state.locked_until:
            if current_now - state.locked_until >= self.config.window_s:
                state.lockout_count = 0
            state.locked_until = None

    def is_locked(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """Return ``(locked, retry_after_seconds)`` for ``key`` at ``now``."""
        current_now = self._resolve_now(now)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                return (False, 0.0)
            self._prune_state(state, current_now)
            if state.locked_until is not None and current_now < state.locked_until:
                return (True, state.locked_until - current_now)
            return (False, 0.0)

    def record_failure(
        self, key: str, *, now: float | None = None
    ) -> dict[str, object]:
        """Record a failed login attempt for ``key`` and return updated lockout status."""
        current_now = self._resolve_now(now)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _AccountLockoutState()
                self._states[key] = state

            self._prune_state(state, current_now)

            if state.locked_until is not None and current_now < state.locked_until:
                remaining_s = state.locked_until - current_now
                return {
                    "key": key,
                    "locked": True,
                    "retry_after_s": remaining_s,
                    "attempts": self.config.max_attempts,
                    "remaining_attempts": 0,
                    "lockout_count": state.lockout_count,
                    "locked_until": state.locked_until,
                }

            state.failures.append(current_now)
            attempts = len(state.failures)

            if attempts >= self.config.max_attempts:
                state.lockout_count += 1
                duration = min(
                    self.config.base_lockout_s
                    * (self.config.backoff_factor ** (state.lockout_count - 1)),
                    self.config.max_lockout_s,
                )
                state.locked_until = current_now + duration
                state.failures.clear()
                return {
                    "key": key,
                    "locked": True,
                    "retry_after_s": duration,
                    "attempts": attempts,
                    "remaining_attempts": 0,
                    "lockout_count": state.lockout_count,
                    "locked_until": state.locked_until,
                }

            return {
                "key": key,
                "locked": False,
                "retry_after_s": 0.0,
                "attempts": attempts,
                "remaining_attempts": self.config.max_attempts - attempts,
                "lockout_count": state.lockout_count,
                "locked_until": None,
            }

    def record_success(self, key: str) -> None:
        """Clear failed attempts and lockout state after a successful authentication."""
        with self._lock:
            self._states.pop(key, None)

    def reset(self, key: str) -> None:
        """Administratively reset all lockout tracking state for ``key``."""
        with self._lock:
            self._states.pop(key, None)
