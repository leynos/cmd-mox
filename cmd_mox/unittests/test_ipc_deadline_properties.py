"""Property tests for the IPC deadline and retry range invariants.

The table tests pin representative boundaries. These properties check the
rules that must hold across the whole float range: a positive budget is never
shortened, a spent budget is the only zero wait, a completion is accepted only
before expiry, and a retry delay stays between its floor and its jittered
ceiling.
"""

from __future__ import annotations

import math

import hypothesis.strategies as st
from hypothesis import given, settings

from cmd_mox.ipc import _deadline, _retry

# The suite runs under xdist, so the default 200 ms deadline is noise rather
# than a signal. Generated values are cheap and repeatable.
_PROPERTY_SETTINGS = settings(deadline=None)

# Finite floats without NaN or infinity, which the validators reject.
_FINITE = st.floats(allow_nan=False, allow_infinity=False)

# Finite non-negative floats, the domain of a configured timeout or backoff.
_NON_NEGATIVE = st.floats(
    min_value=0.0,
    max_value=1e18,
    allow_nan=False,
    allow_infinity=False,
)

_MAX_WAIT_SECONDS = _deadline.MAX_FINITE_WAIT_MS / 1000


class _Clock:
    """Monotonic clock whose reading the test sets directly."""

    def __init__(self, now: float = 0.0) -> None:
        """Start the clock at *now*."""
        self.now = now

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now


@_PROPERTY_SETTINGS
@given(_NON_NEGATIVE)
def test_timeout_ms_is_a_bounded_positive_wait(timeout: float) -> None:
    """A configured timeout converts to between one millisecond and the cap."""
    wait = _deadline.timeout_ms(timeout)

    assert 1 <= wait <= _deadline.MAX_FINITE_WAIT_MS, "the wait left its range"
    assert wait >= min(math.floor(timeout * 1000), _deadline.MAX_FINITE_WAIT_MS), (
        "the wait was shorter than the whole milliseconds in the timeout"
    )


@_PROPERTY_SETTINGS
@given(_FINITE)
def test_remaining_ms_never_shortens_a_live_budget(left: float) -> None:
    """A positive remainder waits at least its rounded-up whole milliseconds.

    A spent remainder yields zero, and no remainder exceeds the finite-wait
    cap. The rounding-up rule is what stops a positive sub-millisecond budget
    from becoming a zero-length check.
    """
    clock = _Clock()
    wait = _deadline.remaining_ms(left, clock=clock)

    if left <= 0:
        assert wait == 0, "a spent budget produced a wait"
        return
    whole = math.ceil(min(left, _MAX_WAIT_SECONDS) * 1000)
    expected = min(_deadline.MAX_FINITE_WAIT_MS, max(1, whole))

    assert wait == expected, "the rounded-up millisecond budget changed"
    assert 1 <= wait <= _deadline.MAX_FINITE_WAIT_MS, "the wait left its range"


@_PROPERTY_SETTINGS
@given(_FINITE, _FINITE)
def test_wait_with_budget_accepts_completions_only_before_expiry(
    finish_at: float, deadline: float
) -> None:
    """A completion is accepted exactly when it lands before the deadline."""
    clock = _Clock()
    completed = 0
    timeout = 258

    def wait(_wait_ms: int) -> int:
        """Finish the operation at *finish_at* on the test clock."""
        clock.now = finish_at
        return completed

    result = _deadline.wait_with_budget(
        deadline,
        wait,
        (completed, timeout),
        clock=clock,
    )

    assert result == (completed if finish_at < deadline else timeout), (
        "a completion outside the budget was accepted or a timely one refused"
    )


@_PROPERTY_SETTINGS
@given(st.integers(min_value=0, max_value=1000), _NON_NEGATIVE, _NON_NEGATIVE)
def test_retry_delay_stays_between_its_floor_and_jittered_ceiling(
    attempt: int, backoff: float, jitter: float
) -> None:
    """A retry delay never falls below its floor or exceeds its jitter bound."""
    bounded_jitter = min(jitter, 1.0)
    delay = _retry.calculate_retry_delay(attempt, backoff, bounded_jitter)

    ceiling = backoff * (attempt + 1) * (1.0 + bounded_jitter)
    assert delay >= _retry.MIN_RETRY_SLEEP, "the retry delay fell below its floor"
    assert delay <= max(_retry.MIN_RETRY_SLEEP, ceiling), (
        "the retry delay exceeded its jittered ceiling"
    )
