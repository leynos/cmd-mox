"""Keep one monotonic timeout budget across IPC operations.

Compute a deadline once for a request and pass it through connection retries,
server receives, and response reads. Inject the monotonic clock so tests can
control deadline progression without replacing process-wide time functions.
Ask :func:`remaining` before each blocking operation so the timeout applied to
each attempt is limited by the original budget.

This module owns every deadline contract in :mod:`cmd_mox.ipc`:

* :func:`compute_deadline` turns a relative timeout into an absolute
  :func:`time.monotonic` reading;
* :func:`remaining` returns the strictly positive budget left, raising
  :class:`TimeoutError` once it is spent;
* :func:`remaining_or_none` returns the same budget, or ``None`` once spent;
* :func:`remaining_ms` converts the budget to whole milliseconds for Win32
  waits, reserving one millisecond while any budget remains and yielding
  ``0`` only once it is spent;
* :func:`timeout_ms` converts a configured relative timeout to whole
  milliseconds, clamping to at least one;
* :func:`capped_wait_has_budget_left` distinguishes a finite-wait cap from a
  spent deadline after a ``WAIT_TIMEOUT``.

Both millisecond conversions cap the result at the largest finite wait a Win32
call accepts, so a finite but enormous timeout is still a bounded wait. A
capped wait that returns ``WAIT_TIMEOUT`` has not necessarily spent the
deadline, so callers re-wait while budget remains instead of cancelling I/O.

A remainder of exactly ``0.0`` counts as expired. Callers that treat an absent
deadline as "unbounded" must test ``is None`` rather than truthiness, because a
computed deadline is an absolute clock reading that may legitimately be ``0``.

Examples
--------
``clock = time.monotonic``
``deadline = compute_deadline(timeout, clock=clock)``
``sock.settimeout(remaining(deadline, clock=clock))``
``win32event.WaitForMultipleObjects(handles, False, remaining_ms(deadline))``
"""

from __future__ import annotations

import collections.abc as cabc
import time
import typing as typ

type _MonotonicClock = cabc.Callable[[], float]

#: Fixed diagnostic raised by every deadline expiry. Callers that need a
#: transport-specific message translate this at their own boundary.
TIMEOUT_MESSAGE: typ.Final[str] = "IPC client operation timed out"

#: Largest finite millisecond wait the Win32 wait functions accept;
#: ``0xFFFF_FFFF`` is reserved for ``INFINITE``. The timeout validators only
#: require a configured timeout to be finite, so a value such as ``1e308``
#: would otherwise overflow: ``int(1e308 * 1000)`` is ``int(inf)``, which
#: raises :class:`OverflowError` instead of waiting.
MAX_FINITE_WAIT_MS: typ.Final[int] = 0xFFFF_FFFE

#: Seconds whose conversion to milliseconds still fits
#: :data:`MAX_FINITE_WAIT_MS`.
_MAX_WAIT_SECONDS: typ.Final[float] = MAX_FINITE_WAIT_MS / 1000


def _monotonic(clock: _MonotonicClock | None) -> _MonotonicClock:
    """Return the selected monotonic clock, defaulting to :func:`time.monotonic`."""
    return time.monotonic if clock is None else clock


def compute_deadline(
    timeout: float,
    *,
    clock: _MonotonicClock | None = None,
) -> float:
    """Return the monotonic deadline *timeout* seconds from now.

    A supplied clock makes deadline progression deterministic in tests.
    Runtime callers can omit it to use ``time.monotonic``.

    Returns
    -------
    float
        The deadline on the selected monotonic clock's time scale.
    """
    return _monotonic(clock)() + timeout


def remaining(
    deadline: float,
    *,
    clock: _MonotonicClock | None = None,
) -> float:
    """Return the strictly positive time remaining before *deadline*.

    A supplied clock makes deadline progression deterministic in tests.
    Runtime callers can omit it to use ``time.monotonic``.

    Returns
    -------
    float
        The positive time left before the deadline.

    Raises
    ------
    TimeoutError
        The deadline has already passed, including when the remainder is
        exactly ``0.0``.
    """
    left = remaining_or_none(deadline, clock=clock)
    if left is None:
        raise TimeoutError(TIMEOUT_MESSAGE)
    return left


def remaining_or_none(
    deadline: float,
    *,
    clock: _MonotonicClock | None = None,
) -> float | None:
    """Return the strictly positive time left before *deadline*, or ``None``.

    Parameters
    ----------
    deadline:
        An absolute reading on the selected monotonic clock.
    clock:
        Clock used to read the current time, defaulting to
        :func:`time.monotonic`.

    Returns
    -------
    float | None
        The remaining seconds, or ``None`` once the remainder is zero or
        negative.
    """
    left = deadline - _monotonic(clock)()
    return left if left > 0 else None


def _milliseconds(seconds: float) -> int:
    """Convert *seconds* to whole milliseconds, truncated and capped."""
    bounded = min(seconds, _MAX_WAIT_SECONDS)
    return min(MAX_FINITE_WAIT_MS, max(0, int(bounded * 1000)))


def remaining_ms(
    deadline: float,
    *,
    clock: _MonotonicClock | None = None,
) -> int:
    """Return the whole milliseconds left before *deadline*.

    Any positive remainder yields at least one millisecond, because a Win32
    wait of ``0`` checks the event once instead of waiting, which would report
    expiry while budget remains. Only a spent deadline yields ``0``. A
    remainder too large for a Win32 timeout parameter is capped rather than
    overflowing the conversion.

    Returns
    -------
    int
        Non-negative whole milliseconds remaining.
    """
    left = remaining_or_none(deadline, clock=clock)
    return 0 if left is None else max(1, _milliseconds(left))


def capped_wait_has_budget_left(
    wait_ms: int,
    deadline: float,
    *,
    clock: _MonotonicClock | None = None,
) -> bool:
    """Return whether a ``WAIT_TIMEOUT`` ended a capped wait with budget left.

    A wait of :data:`MAX_FINITE_WAIT_MS` can expire while the deadline is still
    further away, so treating every ``WAIT_TIMEOUT`` as expiry would cancel
    I/O early. An uncapped wait was given the whole remainder, so its
    ``WAIT_TIMEOUT`` means the deadline has passed.

    Returns
    -------
    bool
        ``True`` when the wait was capped and the deadline still has budget.
    """
    return (
        wait_ms == MAX_FINITE_WAIT_MS
        and remaining_or_none(deadline, clock=clock) is not None
    )


def timeout_ms(timeout: float) -> int:
    """Convert a relative *timeout* in seconds to whole milliseconds.

    The result is clamped to at least one millisecond: Win32 treats ``0`` as
    "return immediately", which would defeat a sub-millisecond wait rather than
    bounding it. A timeout too large for a Win32 timeout parameter is capped so
    the conversion cannot overflow.

    Parameters
    ----------
    timeout:
        A positive, finite timeout in seconds.

    Returns
    -------
    int
        The timeout in milliseconds, always at least ``1``.
    """
    return max(1, _milliseconds(timeout))


def wait_with_budget(
    deadline: float,
    wait: cabc.Callable[[int], int],
    *,
    wait_timeout: int,
    clock: _MonotonicClock | None = None,
) -> int:
    """Call *wait* within *deadline*, re-waiting when only the cap expired.

    A wait of :data:`MAX_FINITE_WAIT_MS` can time out while the deadline is
    still further away, so a single ``WAIT_TIMEOUT`` cannot be read as expiry.
    Re-waiting on the same pending operation is the only way to honour a
    budget beyond the finite-wait cap without cancelling I/O early.

    Parameters
    ----------
    deadline:
        Absolute monotonic deadline shared by the waits.
    wait:
        Performs one wait for the milliseconds it is given and returns the
        platform's wait result.
    wait_timeout:
        The result value that means "the wait expired".
    clock:
        Clock used to read the current time, defaulting to
        :func:`time.monotonic`.

    Returns
    -------
    int
        The first wait result that is not a timeout over a capped slice.
    """
    while True:
        wait_ms = remaining_ms(deadline, clock=clock)
        result = wait(wait_ms)
        if result != wait_timeout or not capped_wait_has_budget_left(
            wait_ms, deadline, clock=clock
        ):
            return result


__all__ = [
    "MAX_FINITE_WAIT_MS",
    "TIMEOUT_MESSAGE",
    "capped_wait_has_budget_left",
    "compute_deadline",
    "remaining",
    "remaining_ms",
    "remaining_or_none",
    "timeout_ms",
    "wait_with_budget",
]
