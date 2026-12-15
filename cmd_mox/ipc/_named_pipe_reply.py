"""Bounded reply delivery for the named-pipe server.

On a server-side pipe handle ``FlushFileBuffers`` waits until the client has
read the buffered data, but it takes no timeout and cannot be cancelled, so a
client that never reads would block the handler and server shutdown
indefinitely. The transport therefore writes the reply with an overlapped
``WriteFile`` and then issues a bounded overlapped read, treating the peer's
close as the delivery acknowledgement. That read is what bounds a client which
reads slowly or stops reading: the reply gets one deadline and the shutdown
event, and both operations are cancelled and drained in the serving thread
before their buffer and event are released.

A close acknowledges the exchange, not consumption. A reply that fits the pipe
buffer is completed by ``WriteFile`` before the client reads it, so a client
that closes without reading is still reported as delivered. That is the same
guarantee a successful Unix flush gives, and it is the strongest one the
protocol carries.
"""

from __future__ import annotations

import time
import typing as typ

from ._overlapped_io import (
    OverlappedCancelled,
    PipeIoSession,
    read_overlapped_chunk,
    write_overlapped_message,
)
from .windows import (
    ERROR_BROKEN_PIPE,
    ERROR_MORE_DATA,
    ERROR_NO_DATA,
    NamedPipeBackend,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type _WaitForEvent = cabc.Callable[[cabc.Sequence[object], int], int]

#: Bytes requested by the acknowledgement read. Any data at all is a protocol
#: violation, so a one-byte probe is enough; a larger message reports
#: ``ERROR_MORE_DATA``, which is also treated as unexpected data.
_PROBE_SIZE: typ.Final[int] = 1

#: Win32 statuses reporting that the client closed its end of the pipe.
_PEER_CLOSED: typ.Final[frozenset[int]] = frozenset({ERROR_BROKEN_PIPE, ERROR_NO_DATA})


class ReplyTimeoutError(TimeoutError):
    """Raised when a reply cannot be delivered inside its budget.

    The transport reports this separately from the shared
    :class:`TimeoutError` the request read raises, because the two mean
    different things to an operator: a read timeout is a client that never
    finished sending, whereas a reply timeout is a handler whose answer the
    client stopped waiting for.

    Attributes
    ----------
    stopped:
        ``True`` when server shutdown cancelled delivery rather than the
        deadline expiring.
    """

    def __init__(self, *, stopped: bool) -> None:
        """Record whether shutdown rather than the deadline ended delivery."""
        super().__init__("named pipe reply was not delivered within its budget")
        self.stopped = stopped


class ReplyDelivery:
    """Write one reply and confirm that the client received it.

    Parameters
    ----------
    backend:
        The Win32 port the transport was built with.
    stop_handle:
        The server's shutdown event, or ``None`` for a delivery that may only
        be bounded by its deadline.
    wait:
        Waits over the given handles, returning the ``WaitForMultipleObjects``
        result. The transport injects its own so its clocked waits stay
        observable.
    clock:
        Clock used to read the current time.

    Notes
    -----
    Confirmation is bounded by the reply deadline. A client that keeps the
    pipe open past it has its probe read cancelled and drained, and delivery
    raises :class:`ReplyTimeoutError`, a :class:`TimeoutError` subclass that the
    serving layer reports as a ``response_dropped`` connection outcome with
    category ``timeout`` (or as a shutdown when the server is stopping).
    ``deliver`` returns ``False`` only when the client sends more data instead
    of closing, leaving the reply unconfirmed.
    """

    def __init__(
        self,
        backend: NamedPipeBackend,
        *,
        stop_handle: cabc.Callable[[], object] | None = None,
        wait: _WaitForEvent | None = None,
        clock: cabc.Callable[[], float] = time.monotonic,
    ) -> None:
        """Store the port and the transport's shutdown handle, wait, and clock."""
        self._backend = backend
        self._stop_handle = stop_handle
        self._wait = wait
        self._clock = clock

    def _session(self) -> PipeIoSession:
        """Build the I/O session for this delivery's endpoint.

        Returns
        -------
        PipeIoSession
            The backend, resolved shutdown event, wait seam, and clock.
        """
        stop = None if self._stop_handle is None else self._stop_handle()
        return PipeIoSession(
            backend=self._backend,
            stop=stop,
            wait=self._wait,
            clock=self._clock,
        )

    def deliver(self, handle: object, payload: bytes, deadline: float) -> bool:
        """Write *payload*, then wait for the client to acknowledge it.

        Returns
        -------
        bool
            ``True`` when the client closed the pipe after the reply was
            queued, which is the only acknowledgement the protocol carries;
            ``False`` when it sent more data instead, leaving delivery
            unconfirmed.

        Raises
        ------
        ReplyTimeoutError
            If *deadline* expires before the write completes or before the
            client closes, or if the server stops first. The pending operation
            is cancelled and drained before the error propagates.
        """
        session = self._session()
        try:
            session.require_budget(deadline)
            write_overlapped_message(session, handle, payload, deadline=deadline)
            return self._confirm(session, handle, deadline)
        except OverlappedCancelled as exc:
            raise ReplyTimeoutError(stopped=not exc.timed_out) from None

    def _confirm(self, session: PipeIoSession, handle: object, deadline: float) -> bool:
        """Wait for the client to close the pipe after the reply is queued.

        Returns
        -------
        bool
            ``True`` when the read reports the peer closed, ``False`` when the
            peer sent data instead.

        Notes
        -----
        A read that outlives *deadline*, or one interrupted by a server stop,
        is cancelled and drained before :class:`ReplyTimeoutError` propagates.
        """
        # Refuse to allocate the probe for a read the budget already forbids.
        session.require_budget(deadline)
        try:
            read_overlapped_chunk(
                session,
                handle,
                chunk_size=_PROBE_SIZE,
                deadline=deadline,
            )
        except self._backend.error as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _PEER_CLOSED:
                # A close is confirmation only inside the budget. A synchronous
                # close carries no wait that already accepted it, so this is the
                # check that enforces the deadline on it.
                session.require_budget(deadline)
                return True
            if winerror == ERROR_MORE_DATA:
                # The client wrote again instead of closing, so its request
                # stream is still live and nothing confirms that it read the
                # reply.
                return False
            raise
        # A completed read means the client sent another message; a zero-byte
        # message is equally unexpected.
        return False


__all__ = ["ReplyDelivery", "ReplyTimeoutError"]
