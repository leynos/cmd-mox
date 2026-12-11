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
  waits, rounding up so the wait is never shorter than the budget and
  yielding ``0`` only once it is spent;
* :func:`timeout_ms` converts a configured relative timeout to whole
  milliseconds, clamping to at least one;

Both millisecond conversions cap the result at the largest finite wait a Win32
call accepts, so a finite but enormous timeout is still a bounded wait. A
wait that returns ``WAIT_TIMEOUT`` need not have spent the deadline - a
finite cap, or a platform returning early - so :func:`wait_with_budget`
rechecks the absolute deadline and re-waits while budget remains.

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
import math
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


def resolve_deadline(
    timeout: float,
    *,
    deadline: float | None = None,
    fallback: float | None = None,
    compute: cabc.Callable[[float], float] = compute_deadline,
) -> float:
    """Return the absolute deadline an operation should share.

    An explicit *deadline* wins, then *fallback* (typically a context's shared
    deadline), then one computed *timeout* seconds from now. *compute* builds
    the fresh deadline, so a caller can keep its own injectable clock seam.
    The caller decides when to check the returned budget, because a transport
    may still need to prepare work that the shared deadline should cover.

    Returns
    -------
    float
        The resolved deadline on the monotonic clock.
    """
    if deadline is not None:
        return deadline
    if fallback is not None:
        return fallback
    return compute(timeout)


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

    A positive remainder is rounded up to whole milliseconds, so the wait it
    asks for is never shorter than the budget it must honour. Truncating would
    let a 1.5 ms remainder wait 1 ms and report expiry with time left, and a
    sub-millisecond remainder would become the ``0`` that checks the event
    once instead of waiting. Only a spent deadline yields ``0``. A remainder
    too large for a Win32 timeout parameter is capped rather than overflowing
    the conversion.

    Returns
    -------
    int
        Non-negative whole milliseconds remaining.
    """
    left = remaining_or_none(deadline, clock=clock)
    if left is None:
        return 0
    bounded = min(left, _MAX_WAIT_SECONDS)
    return min(MAX_FINITE_WAIT_MS, max(1, math.ceil(bounded * 1000)))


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
    signals: tuple[int, int],
    *,
    clock: _MonotonicClock | None = None,
) -> int:
    """Call *wait* within *deadline*, accepting only an in-budget completion.

    A single ``WAIT_TIMEOUT`` cannot be read as expiry: a wait capped at
    :data:`MAX_FINITE_WAIT_MS` can end while the deadline is still further
    away, and a platform may return early. Re-waiting on the same pending
    operation while budget remains is the only way to honour the deadline
    without cancelling I/O prematurely. A completion is likewise accepted only
    while budget remains, because a wait can return just after the deadline
    with the operation finished.

    Parameters
    ----------
    deadline:
        Absolute monotonic deadline shared by the waits.
    wait:
        Performs one wait for the milliseconds it is given and returns the
        platform's wait result.
    signals:
        The ``(completed, timeout)`` result values for the platform wait. Any
        other value, such as a shutdown signal, is returned unchanged.
    clock:
        Clock used to read the current time, defaulting to
        :func:`time.monotonic`.

    Returns
    -------
    int
        The completed value while budget remains, otherwise the timeout value
        or the first result that is neither a completion nor a timeout.
    """
    completed, timeout = signals
    while True:
        result = wait(remaining_ms(deadline, clock=clock))
        if result == completed:
            if remaining_or_none(deadline, clock=clock) is None:
                return timeout
            return result
        if result != timeout:
            return result
        if remaining_or_none(deadline, clock=clock) is None:
            return result


__all__ = [
    "MAX_FINITE_WAIT_MS",
    "TIMEOUT_MESSAGE",
    "compute_deadline",
    "remaining",
    "remaining_ms",
    "remaining_or_none",
    "resolve_deadline",
    "timeout_ms",
    "wait_with_budget",
]
