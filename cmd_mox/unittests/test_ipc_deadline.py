"""Unit tests for the shared IPC deadline arithmetic."""

from __future__ import annotations

import time

import pytest

from cmd_mox.ipc import _deadline

#: Largest finite millisecond wait a Win32 wait call accepts.
_MAX_WAIT_MS = _deadline.MAX_FINITE_WAIT_MS


class _FakeClock:
    """A monotonic clock whose reading the test advances explicitly."""

    def __init__(self, now: float = 0.0) -> None:
        """Start the clock at *now*."""
        self.now = now

    def __call__(self) -> float:
        """Return the current fake reading."""
        return self.now


def test_compute_deadline_offsets_the_injected_clock() -> None:
    """A deadline is the injected reading plus the timeout."""
    clock = _FakeClock(now=5.0)

    deadline = _deadline.compute_deadline(2.5, clock=clock)

    assert deadline == pytest.approx(7.5), "the timeout was not added to the clock"


def test_compute_deadline_defaults_to_the_monotonic_clock() -> None:
    """Without an injected clock the reading comes from ``time.monotonic``."""
    before = time.monotonic()

    deadline = _deadline.compute_deadline(1.0)

    assert before + 1.0 <= deadline <= time.monotonic() + 1.0, (
        "the default clock did not bound the deadline"
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        pytest.param(0.0, 5.0, id="full-budget"),
        pytest.param(4.0, 1.0, id="partly-spent"),
    ],
)
def test_remaining_returns_the_positive_budget(now: float, expected: float) -> None:
    """Every unexpired reading yields the time left."""
    clock = _FakeClock(now)

    assert _deadline.remaining(5.0, clock=clock) == pytest.approx(expected), (
        "the remaining budget was misreported"
    )


@pytest.mark.parametrize("now", [5.0, 6.0], ids=["exact-expiry", "past-expiry"])
def test_remaining_raises_at_and_after_expiry(now: float) -> None:
    """An exact-zero remainder already counts as expired."""
    clock = _FakeClock(now)

    with pytest.raises(TimeoutError) as excinfo:
        _deadline.remaining(5.0, clock=clock)

    assert str(excinfo.value) == _deadline.TIMEOUT_MESSAGE, (
        "the fixed timeout diagnostic changed"
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        pytest.param(0.0, 5.0, id="positive"),
        pytest.param(5.0, None, id="exact-expiry"),
        pytest.param(6.0, None, id="past-expiry"),
    ],
)
def test_remaining_or_none_reports_absence_without_raising(
    now: float, expected: float | None
) -> None:
    """Expiry is reported as ``None`` rather than an exception."""
    clock = _FakeClock(now)

    assert _deadline.remaining_or_none(5.0, clock=clock) == expected, (
        "expiry was not reported as absence"
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        pytest.param(0.0, 5000, id="whole-seconds"),
        pytest.param(4.9995, 1, id="sub-millisecond-reserves-one"),
        pytest.param(4.9985, 1, id="fractional-millisecond-floor"),
        pytest.param(4.0, 1000, id="whole-millisecond"),
        pytest.param(3.25, 1750, id="fractional-millisecond-truncated"),
        pytest.param(5.0, 0, id="exact-expiry"),
        pytest.param(6.0, 0, id="past-expiry"),
    ],
)
def test_remaining_ms_reserves_one_millisecond_while_budget_remains(
    now: float, expected: int
) -> None:
    """Positive remainders wait at least one millisecond; spent ones wait zero."""
    clock = _FakeClock(now)

    assert _deadline.remaining_ms(5.0, clock=clock) == expected, (
        "the millisecond conversion or clamp changed"
    )


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [
        pytest.param(0.25, 250, id="quarter-second"),
        pytest.param(2.0, 2000, id="two-seconds"),
        pytest.param(0.0004, 1, id="sub-millisecond-clamped"),
        pytest.param(0.0, 1, id="zero-clamped"),
        pytest.param(-1.0, 1, id="negative-clamped"),
    ],
)
def test_timeout_ms_clamps_to_at_least_one(timeout: float, expected: int) -> None:
    """A relative timeout always becomes a wait of at least one millisecond."""
    assert _deadline.timeout_ms(timeout) == expected, "the clamp or conversion changed"


@pytest.mark.parametrize("timeout", [1e308, 1e10], ids=["finite-overflow", "huge"])
def test_timeout_ms_caps_a_timeout_beyond_the_win32_range(timeout: float) -> None:
    """A finite but enormous timeout becomes the largest bounded wait.

    The validators accept any finite timeout, and multiplying such a value by
    1000 can reach ``inf``. Converting that to an integer would raise
    ``OverflowError`` out of the accept loop instead of waiting.
    """
    assert _deadline.timeout_ms(timeout) == _MAX_WAIT_MS, (
        "an unbounded timeout was not capped at the Win32 wait limit"
    )


def test_remaining_ms_caps_a_budget_beyond_the_win32_range() -> None:
    """A deadline far in the future yields the capped wait, not an error."""
    clock = _FakeClock(now=0.0)

    assert _deadline.remaining_ms(1e308, clock=clock) == _MAX_WAIT_MS, (
        "an unbounded remainder was not capped at the Win32 wait limit"
    )


@pytest.mark.parametrize(
    ("wait_ms", "now", "expected"),
    [
        pytest.param(_MAX_WAIT_MS, 0.0, True, id="capped-with-budget"),
        pytest.param(1000, 0.0, False, id="uncapped-wait"),
        pytest.param(_MAX_WAIT_MS, 5.0, False, id="capped-and-spent"),
        pytest.param(_MAX_WAIT_MS, 6.0, False, id="capped-and-past"),
    ],
)
def test_capped_wait_has_budget_left(
    wait_ms: int, now: float, *, expected: bool
) -> None:
    """Only a capped wait over a live deadline earns another wait."""
    clock = _FakeClock(now)

    assert (
        _deadline.capped_wait_has_budget_left(wait_ms, 5.0, clock=clock) is expected
    ), "the capped-wait classification changed"


def test_wait_with_budget_rewaits_only_a_capped_timeout() -> None:
    """A capped timeout re-waits; an uncapped timeout ends the wait at once."""
    clock = _FakeClock(0.0)
    calls: list[int] = []

    def capped_wait(wait_ms: int) -> int:
        """Record the wait and time out once before completing."""
        calls.append(wait_ms)
        return 258 if len(calls) == 1 else 0

    assert (
        _deadline.wait_with_budget(1e18, capped_wait, wait_timeout=258, clock=clock)
        == 0
    ), "the capped wait did not run to completion"
    assert calls == [_MAX_WAIT_MS, _MAX_WAIT_MS], (
        "the capped wait was not repeated at the finite-wait limit"
    )

    calls.clear()

    def uncapped_wait(wait_ms: int) -> int:
        """Record the wait and report a timeout."""
        calls.append(wait_ms)
        return 258

    assert (
        _deadline.wait_with_budget(5.0, uncapped_wait, wait_timeout=258, clock=clock)
        == 258
    ), "an uncapped timeout was retried instead of ending the wait"
    assert calls == [5000], "the whole remainder was not spent on one wait"
