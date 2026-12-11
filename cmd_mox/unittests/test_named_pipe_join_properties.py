"""Property tests for the bounded named-pipe client join.

The table tests pin representative join budgets. This property checks the rule
that must hold across every clock step sequence: each join receives exactly the
budget left at that moment, no join starts once the deadline is spent, and the
sweep reports completion only when every thread was joined.
"""

from __future__ import annotations

import threading

import hypothesis.strategies as st
from hypothesis import given, settings

from cmd_mox.ipc._named_pipe_limits import join_threads_before

# The suite runs under xdist, so the default 200 ms deadline is noise rather
# than a signal. Generated values are cheap and repeatable.
_PROPERTY_SETTINGS = settings(deadline=None)

# Join steps and deadline offsets, all finite and non-negative or signed.
_STEP = st.floats(
    min_value=0.0,
    max_value=1e12,
    allow_nan=False,
    allow_infinity=False,
)
_OFFSET = st.floats(
    min_value=-1e12,
    max_value=1e12,
    allow_nan=False,
    allow_infinity=False,
)


class _Clock:
    """Monotonic clock whose reading a join step advances."""

    def __init__(self, now: float = 0.0) -> None:
        """Start the clock at *now*."""
        self.now = now

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now


class _RecordingThread(threading.Thread):
    """Thread double that records its join budget and advances the clock."""

    def __init__(self, clock: _Clock, step: float) -> None:
        """Bind the shared clock and the time this join consumes."""
        super().__init__(daemon=True)
        self._clock = clock
        self._step = step
        self.timeouts: list[float | None] = []

    def join(self, timeout: float | None = None) -> None:
        """Record the budget and advance the clock instead of blocking."""
        self.timeouts.append(timeout)
        self._clock.now += self._step


def _expected_budgets(steps: list[float], deadline: float) -> tuple[list[float], float]:
    """Return the join budgets the sweep should issue and its final clock."""
    budgets: list[float] = []
    now = 0.0
    for step in steps:
        left = deadline - now
        if left <= 0:
            break
        budgets.append(left)
        now += step
    return budgets, now


def _expected_join_counts(thread_count: int, joined: int) -> list[int]:
    """Return how many times each thread should be joined."""
    return [1 if index < joined else 0 for index in range(thread_count)]


@_PROPERTY_SETTINGS
@given(steps=st.lists(_STEP, max_size=8), offset=_OFFSET)
def test_join_threads_before_never_joins_past_the_deadline(
    steps: list[float], offset: float
) -> None:
    """Every join gets the remaining budget and none starts after expiry."""
    clock = _Clock()
    threads = [_RecordingThread(clock, step) for step in steps]
    expected_budgets, now = _expected_budgets(steps, offset)

    result = join_threads_before(threads, offset, clock=clock)

    joined = len(expected_budgets)
    recorded = [timeout for thread in threads for timeout in thread.timeouts]
    assert result is (joined == len(steps)), "the sweep completion decision changed"
    assert recorded == expected_budgets, "a join received the wrong remaining budget"
    assert all(timeout is not None and timeout > 0 for timeout in recorded), (
        "a join started after the deadline"
    )
    assert [len(thread.timeouts) for thread in threads] == _expected_join_counts(
        len(steps), joined
    ), "a thread joined out of order"
    if joined < len(steps):
        assert offset - now <= 0, "the sweep abandoned a thread with budget left"
