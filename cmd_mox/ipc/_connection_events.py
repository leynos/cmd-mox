"""Transport-neutral connection outcome vocabulary for the IPC servers.

Both servers report the same connection lifecycle: a request arrives, may time
out, may be closed by the peer, may be refused for size or capacity, and its
reply may be dropped. The Unix-domain socket server and the Windows named-pipe
server both speak the vocabulary defined here, so an operator reading logs or
counter snapshots does not have to work out which platform wrote a record
before interpreting it.

The outcome and category sets are closed and fixed by this module. Only the
categories declared here, the shared backend categories, and the named-pipe
resource-lifecycle categories are retained in counter keys; an arbitrary value
a caller might pass is dropped from the key so an unbounded dimension cannot
expand the counter registry.

Nothing derived from request content is ever reported. A connection report
carries only a bounded outcome, a bounded category, an elapsed duration, a
bounded correlation identifier, and a byte count, never a payload, a path, a
pipe name, or an exception message.

Examples
--------
``emit_connection_outcome(ConnectionReport("receive_timeout", "timeout"))``
``emit_connection_outcome(ConnectionReport("receive_closed", "peer_closed"))``
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import logging

from . import _observability

#: Operation name shared by every connection event, on either transport.
CONNECTION_OPERATION: typ.Final[str] = "ipc.server.connection"

#: Fixed log message. It must never interpolate event data.
CONNECTION_EVENT_MESSAGE: typ.Final[str] = "IPC server connection outcome"

#: Terminal state of one connection at a transport-neutral boundary.
type ConnectionOutcome = typ.Literal[
    "receive_timeout",
    "receive_closed",
    "response_dropped",
    "read_size_rejected",
    "rejected",
]

#: Bounded failure label for a connection outcome.
#:
#: The three transport-neutral labels are the vocabulary both transports share:
#: ``timeout`` when the connection budget expired, ``peer_closed`` when the
#: peer disconnected, and ``transport_error`` for any other transport failure.
#: The remaining labels describe resource refusals that end a connection before
#: any request is served. ``ServerStopping`` is emitted only by a transport
#: whose accept path can still admit a client while shutting down.
type ConnectionErrorCategory = typ.Literal[
    "timeout",
    "peer_closed",
    "transport_error",
    "MessageTooLargeError",
    "ClientLimitReached",
    "ThreadStartFailed",
    "ServerStopping",
]


@dc.dataclass(frozen=True, slots=True)
class ConnectionReport:
    """Bounded metadata describing one refused, stalled, or completed connection.

    The fields are exactly the dimensions the connection event carries, so a
    call site states which outcome carries which detail and the emitter stays a
    single-argument function that cannot drift from the event shape.

    Parameters
    ----------
    outcome:
        Terminal state of the connection at the reporting boundary.
    error_category:
        Bounded failure label for the outcome.
    started:
        A :func:`time.perf_counter` reading taken when the connection began, or
        ``None`` when the outcome has no start time (an admission refusal).
    correlation_id:
        Bounded identifier shared with the client record, or ``None``.
    message_size:
        Bytes observed when a read was refused for exceeding the size limit.
    """

    outcome: ConnectionOutcome
    error_category: ConnectionErrorCategory
    started: float | None = None
    correlation_id: str | None = None
    message_size: int | None = None


def emit_connection_outcome(
    report: ConnectionReport,
    *,
    logger: logging.Logger,
    transport: _observability.Transport,
) -> None:
    """Emit bounded metadata for one connection outcome.

    Parameters
    ----------
    report:
        The bounded connection report to emit.
    logger:
        Logger for the transport that observed the outcome, so records stay
        attributed to the module whose behaviour they describe.
    transport:
        Which transport produced the record.
    """
    duration_ms = (
        None if report.started is None else _observability.elapsed_ms(report.started)
    )
    _observability.emit(
        _observability.IPCEvent(
            operation=CONNECTION_OPERATION,
            transport=transport,
            outcome=report.outcome,
            error_category=report.error_category,
            duration_ms=duration_ms,
            message_size=report.message_size,
            correlation_id=report.correlation_id,
        ),
        logger=logger,
        message=CONNECTION_EVENT_MESSAGE,
    )


def connection_reporter(
    logger: logging.Logger, transport: _observability.Transport
) -> cabc.Callable[[ConnectionReport], None]:
    """Bind one transport's logger and name into a single-argument emitter.

    Each transport binds its reporter once at module scope, so a call site only
    states the outcome it observed. Building the reporter here rather than in
    each transport keeps one implementation of the emit call, so the two
    transports cannot drift in how they render the shared vocabulary.

    Parameters
    ----------
    logger:
        Logger for the transport that observes the outcomes.
    transport:
        Which transport the bound reporter describes.

    Returns
    -------
    collections.abc.Callable[[ConnectionReport], None]
        A callable emitting one report through this module.
    """

    def report(event: ConnectionReport) -> None:
        """Emit *event* through this module's shared emitter."""
        emit_connection_outcome(event, logger=logger, transport=transport)

    return report


__all__ = [
    "CONNECTION_EVENT_MESSAGE",
    "CONNECTION_OPERATION",
    "ConnectionErrorCategory",
    "ConnectionOutcome",
    "ConnectionReport",
    "connection_reporter",
    "emit_connection_outcome",
]
