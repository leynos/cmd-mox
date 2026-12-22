"""One overlapped-I/O lifecycle shared by both named-pipe endpoints.

A pipe handle opened with ``FILE_FLAG_OVERLAPPED`` may only be used through an
``OVERLAPPED`` structure, and every such operation must be collected before its
buffer is released. Both ends of the transport need the same four steps:

1. check the deadline, then create the overlapped structure and its event;
2. issue the operation, treating ``ERROR_IO_PENDING`` - returned *or* raised -
   as "still in flight";
3. wait on the operation event and, on the server, the shutdown event, using
   the remaining absolute budget;
4. collect the result, or cancel and drain the operation first when the
   deadline expires, the server stops, or the wait itself fails.

Keeping that lifecycle here is what gives both endpoints one cancellation
model. Neither end needs a helper thread, a ``CancelSynchronousIo`` call, or a
funnel that carries a worker's exception back to its caller: the thread that
issued the operation is the thread that waits, cancels, drains, and unwinds.

The functions below build on :func:`run_overlapped`. :func:`read_overlapped_chunk`
adds the reusable read buffer a chunked message read needs, and
:func:`write_overlapped_message` adds the whole-message write and its
full-length check.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import time
import typing as typ

from .deadline import _monotonic, remaining_or_none, wait_with_budget
from .windows import (
    ERROR_IO_INCOMPLETE,
    ERROR_IO_PENDING,
    ERROR_MORE_DATA,
    NamedPipeBackend,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type _Clock = cabc.Callable[[], float]
type _StartOperation = cabc.Callable[[object], tuple[int, object]]
type _Wait = cabc.Callable[[cabc.Sequence[object], int], int]


@dc.dataclass(frozen=True, slots=True)
class PipeIoSession:
    """The collaborators every overlapped operation on one pipe endpoint needs.

    The backend, the shutdown event, the wait seam, and the clock always travel
    together: they describe *where* and *how* an endpoint performs I/O, as
    opposed to *what* one operation does. Grouping them keeps each operation's
    own signature down to the handle, the payload or buffer, and its deadline.

    Parameters
    ----------
    backend:
        The Win32 port the pipe handle was opened through.
    stop:
        Optional shutdown event, signalled when the server is stopping. Its
        presence is what lets a wait end on shutdown rather than only on the
        deadline; the client leaves it ``None``.
    wait:
        Performs one wait over the given handles and milliseconds, defaulting
        to the backend's own ``WaitForMultipleObjects``. The server injects its
        own so its clocked waits stay observable.
    clock:
        Clock used to read the current time, defaulting to
        :func:`time.monotonic`. Resolved per call rather than bound at import,
        so a test that replaces ``time.monotonic`` is honoured.
    """

    backend: NamedPipeBackend
    stop: object | None = None
    wait: _Wait | None = None
    clock: _Clock | None = None

    def require_budget(self, deadline: float) -> float:
        """Return the budget left before *deadline* for this session's clock.

        Returns
        -------
        float
            The strictly positive seconds remaining before *deadline*.
        """
        return require_budget(deadline, clock=self._resolved_clock())

    def _resolved_clock(self) -> _Clock:
        """Return this session's clock, defaulting to ``time.monotonic``."""
        return _monotonic(self.clock)


@dc.dataclass(frozen=True, slots=True)
class _InFlight:
    """One issued overlapped operation and the handles that track it.

    ``handle`` is the pipe instance, ``overlapped`` the structure Win32 tracks
    the operation through, and ``event`` the manual-reset event the wait
    observes. They are created and released together, so they travel together.
    """

    handle: object
    overlapped: object
    event: object


class OverlappedCancelled(Exception):  # ruff: ignore[exception-class-without-error-suffix] - names an internal control-flow signal, not a user-facing error
    """Internal signal that an overlapped operation was cancelled.

    Attributes
    ----------
    timed_out:
        ``True`` when the operation's deadline expired, ``False`` when the
        server's shutdown event cancelled it.
    """

    def __init__(self, *, timed_out: bool) -> None:
        """Record whether the deadline rather than shutdown cancelled it."""
        super().__init__("overlapped operation cancelled")
        self.timed_out = timed_out


class PipeWriteError(RuntimeError):
    """Raised when a whole-message write reports a short transfer.

    A message-mode pipe write is all-or-nothing, so a byte count short of the
    payload means the peer received a truncated message. Only the two byte
    counts are reported; payload content is never retained or logged.

    Attributes
    ----------
    written:
        Bytes the completed write reported.
    expected:
        Payload length the write was expected to transfer.
    """

    def __init__(self, *, written: int, expected: int) -> None:
        """Store the transferred and expected byte counts."""
        msg = f"named pipe write transferred {written} of {expected} bytes"
        super().__init__(msg)
        self.written = written
        self.expected = expected


def require_budget(deadline: float, *, clock: _Clock | None = None) -> float:
    """Return the budget left before *deadline*, or cancel the operation.

    Parameters
    ----------
    deadline:
        Absolute reading on *clock* the operation must finish before.
    clock:
        Clock used to read the current time.

    Returns
    -------
    float
        The strictly positive seconds remaining.

    Raises
    ------
    OverlappedCancelled
        If *deadline* has already passed.
    """
    left = remaining_or_none(deadline, clock=_monotonic(clock))
    if left is None:
        raise OverlappedCancelled(timed_out=True)
    return left


#: Upper bound on the cancellation drain. Win32 does not guarantee that a
#: cancellation request completes a pending operation, so a drain that blocked
#: in ``GetOverlappedResult`` could wait indefinitely while the peer keeps the
#: How long the drain polls non-blockingly before it falls back to a blocking
#: wait. A cancellation that the driver honours completes inside this grace, so
#: the caller reports its timeout promptly. A driver that ignores the
#: cancellation is not allowed to leak the ``OVERLAPPED`` and buffer, so the
#: drain then waits for terminal completion rather than releasing memory the
#: kernel might still write into.
_DRAIN_GRACE_SECONDS: typ.Final[float] = 1.0


def _cancel_and_drain(
    backend: NamedPipeBackend, in_flight: _InFlight, *, clock: _Clock | None = None
) -> None:
    """Cancel a pending operation and wait for it to settle.

    Windows requires the ``OVERLAPPED`` structure and its buffer to stay valid
    until the operation completes, so the drain must not release them while the
    operation could still be pending. ``CancelIoEx`` is only guaranteed to
    complete an operation that a driver supports cancelling. The drain
    therefore polls non-blockingly for a short grace - which is where a
    cooperative cancellation settles, letting the caller report promptly - and
    then falls back to a blocking wait so an uncooperative driver cannot cause
    the buffer to be freed underneath the kernel. Either call may fail
    harmlessly (the operation can complete between the timeout and the
    cancellation), so both errors are suppressed.
    """
    resolved = _monotonic(clock)
    deadline = resolved() + _DRAIN_GRACE_SECONDS
    settled = False
    try:
        # Cancel inside the guarded block so the drain still runs if the request
        # itself is interrupted (Ctrl+C), not just if the poll loop is.
        with contextlib.suppress(backend.error):
            backend.cancel_io(in_flight.handle, in_flight.overlapped)
        while remaining_or_none(deadline, clock=resolved) is not None:
            try:
                backend.poll_overlapped_result(in_flight.handle, in_flight.overlapped)
            except backend.error as exc:
                if getattr(exc, "winerror", None) == ERROR_IO_INCOMPLETE:
                    # Still pending; sleep a little and poll again in the grace.
                    time.sleep(0.005)
                    continue
                # A completed-now error (broken pipe, cancelled status, gone)
                # means the operation is settled.
                settled = True
                return
            settled = True
            return
    finally:
        # The grace expired without completion, or an interrupt (Ctrl+C) cut the
        # cancel or the poll loop short: in either case the kernel may still hold
        # the buffer, so wait for the operation to settle before the caller
        # frees it. The finally runs on the interrupt path too, so memory safety
        # never depends on the loop finishing normally.
        if not settled:
            with contextlib.suppress(backend.error):
                backend.get_overlapped_result(in_flight.handle, in_flight.overlapped)


def _issue(
    backend: NamedPipeBackend, start: _StartOperation, overlapped: object
) -> int:
    """Issue one overlapped operation and normalise its immediate status.

    pywin32 reports a still-pending operation either as a returned
    ``ERROR_IO_PENDING`` status or as a raised error carrying that code, so
    both shapes are accepted here.

    Returns
    -------
    int
        ``ERROR_IO_PENDING`` while in flight, otherwise the status the
        operation reported on completion.
    """
    try:
        status, _ = start(overlapped)
    except backend.error as exc:
        if getattr(exc, "winerror", None) != ERROR_IO_PENDING:
            raise
        return ERROR_IO_PENDING
    return status


def _await_completion(
    session: PipeIoSession, in_flight: _InFlight, deadline: float
) -> None:
    """Wait for the pending operation, the deadline, or shutdown.

    Raises
    ------
    OverlappedCancelled
        If the deadline expires or the server stops. A wait that fails for
        another reason also cancels and drains the operation first, then
        re-raises its own error.
    """
    backend = session.backend
    handles: list[object] = (
        [in_flight.event] if session.stop is None else [in_flight.event, session.stop]
    )
    wait_for = backend.wait if session.wait is None else session.wait
    completed: int | None = None
    try:
        completed = wait_with_budget(
            deadline,
            lambda wait_ms: wait_for(handles, wait_ms),
            (backend.WAIT_OBJECT_0, backend.WAIT_TIMEOUT),
            clock=session._resolved_clock(),
        )
    finally:
        if completed != backend.WAIT_OBJECT_0:
            _cancel_and_drain(backend, in_flight, clock=session._resolved_clock())
    if completed == backend.WAIT_OBJECT_0:
        return
    raise OverlappedCancelled(timed_out=completed == backend.WAIT_TIMEOUT)


def run_overlapped(
    session: PipeIoSession,
    handle: object,
    *,
    start: _StartOperation,
    deadline: float,
) -> tuple[int, int]:
    """Issue one overlapped operation and run it to completion.

    Parameters
    ----------
    session:
        The backend, shutdown event, wait seam, and clock for this endpoint.
    handle:
        The overlapped pipe handle to issue *start* on.
    start:
        Issues the operation against the overlapped structure it is given.
    deadline:
        Absolute budget shared by issuing, waiting, and collecting.

    Returns
    -------
    tuple[int, int]
        The completion status and the bytes transferred. A synchronous
        completion keeps the status ``start`` returned, so an immediate
        ``ERROR_MORE_DATA`` continuation is not lost; ``get_overlapped_result``
        reports only the byte count for a completed operation and cannot
        reproduce that status.

    Raises
    ------
    OverlappedCancelled
        If *deadline* expires or the session's stop event is signalled before
        completion. The pending operation is cancelled and drained before the
        signal escapes.

    Notes
    -----
    The event is closed on every path, including a failure raised by *start*
    or by the wait, so no handle outlives the operation that created it.
    """  # ruff: ignore[extraneous-docstring-exception] - OverlappedCancelled is raised by _await_completion and stays caller-visible
    backend = session.backend
    session.require_budget(deadline)
    overlapped, event = backend.create_overlapped()
    in_flight = _InFlight(handle=handle, overlapped=overlapped, event=event)
    try:
        # Creating the structure can consume the budget; never issue I/O
        # without it.
        session.require_budget(deadline)
        status = _issue(backend, start, overlapped)
        if status == ERROR_IO_PENDING:
            # _await_completion owns the buffer from the moment it is called: its
            # first action is to begin its own guarded wait, whose finally drains
            # the operation on expiry, shutdown, a failed wait, or an interrupt.
            _await_completion(session, in_flight, deadline)
            # A pending operation completed normally; its status is success and
            # the byte count comes from collection.
            return 0, backend.get_overlapped_result(handle, overlapped)
        # A synchronous completion can land after a delayed pre-check; it must
        # not be reported as one that missed the deadline. The byte count still
        # comes from collection, but the status is the one ``start`` returned,
        # which is what preserves an immediate ``ERROR_MORE_DATA``.
        session.require_budget(deadline)
        return status, backend.get_overlapped_result(handle, overlapped)
    finally:
        # Closing must not mask a failure already propagating from the body.
        with contextlib.suppress(backend.error):
            backend.close_handle(event)


def read_overlapped_chunk(
    session: PipeIoSession,
    handle: object,
    *,
    chunk_size: int,
    deadline: float,
) -> tuple[int, bytes]:
    """Read one message chunk through a reusable overlapped buffer.

    Parameters
    ----------
    session:
        The backend, shutdown event, wait seam, and clock for this endpoint.
    handle:
        The connected pipe instance to read from.
    chunk_size:
        Bytes the read asks the kernel for; also the capacity of the buffer.
    deadline:
        Absolute budget for the read.

    Returns
    -------
    tuple[int, bytes]
        The ``ReadFile`` status and the bytes transferred. ``ERROR_MORE_DATA``
        reports that the buffer filled and the message continues.

    Raises
    ------
    OverlappedCancelled
        If *deadline* expires or the session's stop event is signalled first.
    """  # ruff: ignore[extraneous-docstring-exception] - OverlappedCancelled is raised by run_overlapped and stays caller-visible
    backend = session.backend
    # Allocating without budget would pin a buffer for a read already refused.
    session.require_budget(deadline)
    buffer = backend.allocate_read_buffer(chunk_size)
    try:
        status, transferred = run_overlapped(
            session,
            handle,
            start=lambda overlapped: backend.read_file(handle, buffer, overlapped),
            deadline=deadline,
        )
    except backend.error as exc:
        if getattr(exc, "winerror", None) != ERROR_MORE_DATA:
            raise
        # A pending read whose collection raises ERROR_MORE_DATA means the
        # buffer filled and the message continues; a filled buffer is by
        # definition ``chunk_size`` bytes.
        return ERROR_MORE_DATA, bytes(memoryview(buffer)[:chunk_size])
    if status == ERROR_MORE_DATA:
        # An immediate ERROR_MORE_DATA keeps its continuation status, so the
        # reader does not stop at a full buffer.
        return ERROR_MORE_DATA, bytes(memoryview(buffer)[:chunk_size])
    return status, bytes(memoryview(buffer)[:transferred])


def write_overlapped_message(
    session: PipeIoSession,
    handle: object,
    payload: bytes,
    *,
    deadline: float,
) -> None:
    """Write *payload* as one whole pipe message.

    The payload is queued whole rather than in chunk-sized pieces, because a
    reader stops at the first status that is not ``ERROR_MORE_DATA``. Nothing
    is flushed: the reply probe read, or the client's own reply read, is what
    establishes that the message left the pipe buffer.

    Parameters
    ----------
    session:
        The backend, shutdown event, wait seam, and clock for this endpoint.
    handle:
        The connected pipe instance to write to.
    payload:
        The bytes to deliver as one message.
    deadline:
        Absolute budget for the write.

    Raises
    ------
    PipeWriteError
        If the completed write transferred fewer bytes than *payload*.
    OverlappedCancelled
        If *deadline* expires or the session's stop event is signalled first.
    """  # ruff: ignore[extraneous-docstring-exception] - OverlappedCancelled is raised by run_overlapped and stays caller-visible
    backend = session.backend
    _status, transferred = run_overlapped(
        session,
        handle,
        start=lambda overlapped: backend.write_file(handle, payload, overlapped),
        deadline=deadline,
    )
    expected = len(payload)
    if transferred != expected:
        raise PipeWriteError(written=transferred, expected=expected)


__all__ = [
    "OverlappedCancelled",
    "PipeIoSession",
    "PipeWriteError",
    "read_overlapped_chunk",
    "require_budget",
    "run_overlapped",
    "write_overlapped_message",
]
