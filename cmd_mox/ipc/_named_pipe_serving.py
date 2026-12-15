"""Serve one named-pipe client and report what happened.

The Windows transport's state object owns the accept loop, admission, and the
cancellable overlapped I/O primitives. This module owns the *policy* of one
client's exchange: read the request, run the shared pipeline, deliver the reply,
and translate each boundary's failure into two independent vocabularies.

The first vocabulary is the transport-neutral connection vocabulary of
:mod:`cmd_mox.ipc._connection_events`. A timeout, a peer close, and a dropped
reply mean the same thing on Windows as on Unix, so they are reported through
that shared seam and retained in counter keys.

The second is the named-pipe worker's own resource lifetime, reported under
:data:`cmd_mox.ipc._named_pipe_limits.WORKER_OPERATION`. Exactly one terminal
worker event is emitted per admitted worker, whatever the connection's fate.

Nothing derived from request content is recorded: the reports carry closed-set
labels, a duration, a bounded correlation identifier, and a byte count only.

Examples
--------
``serve_one_request(state, handle, time.perf_counter())``
"""

from __future__ import annotations

import logging
import typing as typ

from . import _observability
from ._connection_events import ConnectionReport, connection_reporter
from ._named_pipe_limits import (
    PipeReadCancelled,
    WorkerEvent,
    emit_worker_event,
)
from ._server_core import _request_pipeline
from .windows import ERROR_BROKEN_PIPE, ERROR_NO_DATA, PipeMessageTooLargeError

if typ.TYPE_CHECKING:
    from .named_pipe import _NamedPipeState

# The records describe cmd_mox.ipc.named_pipe behaviour, so they use that
# module's logger name. A literal avoids importing the transport, which would
# create a cycle.
logger = logging.getLogger("cmd_mox.ipc.named_pipe")


class ServingStage(typ.NamedTuple):
    """Per-connection state shared by the read, pipeline, and reply stages.

    Grouping the handle, the shared deadline, and the start reading keeps the
    stage helpers' signatures small and makes it impossible for one stage to
    budget or measure against a different connection than another.
    """

    handle: object
    deadline: float
    started: float


#: How one worker's stages ended.
#:
#: ``none`` is a clean exchange, ``read_size_rejected`` an oversize request,
#: ``connection_failed`` a fate already reported through the shared connection
#: vocabulary, and ``server_stopped`` a server shutdown that ended the worker.
type StageFailure = typ.Literal[
    "none", "read_size_rejected", "connection_failed", "server_stopped"
]


@typ.final
class StageResult(typ.NamedTuple):
    """The failure classification and bounded detail of one worker's stages.

    Parameters
    ----------
    failure:
        How the stages ended.
    message_size:
        Bytes observed when a read was refused for exceeding the size limit.
    """

    failure: StageFailure = "none"
    message_size: int | None = None


def is_peer_close(exc: BaseException) -> bool:
    """Whether *exc* reports that the client closed its end of the pipe.

    Returns
    -------
    bool
        ``True`` for ``ERROR_BROKEN_PIPE`` and ``ERROR_NO_DATA``.
    """
    return getattr(exc, "winerror", None) in {ERROR_BROKEN_PIPE, ERROR_NO_DATA}


#: Emit a named-pipe connection event through the shared vocabulary.
report_connection = connection_reporter(logger, "named_pipe")


def serve_one_request(state: _NamedPipeState, handle: object, started: float) -> None:
    """Read, dispatch, and answer one request, emitting both vocabularies.

    Parameters
    ----------
    state:
        The transport state owning the read and reply primitives.
    handle:
        The connected pipe instance to serve.
    started:
        The :func:`time.perf_counter` reading taken when the worker began.

    Notes
    -----
    Dispatch is not interrupted by the deadline: a handler that spends the
    remaining budget still runs to completion and commits its side effects.
    Only delivery is refused, because the client has stopped waiting, so the
    reply is withheld and the connection reports a dropped reply.
    """
    stage = ServingStage(handle, state.connection_deadline(), started)
    try:
        result = _run_stages(state, stage)
    except BaseException:
        # A BaseException from the pipeline (for example a handler raising
        # SystemExit) bypasses the stage reporting, but the worker still owes
        # exactly one terminal event before it unwinds.
        emit_worker_event(
            terminal_worker_event(stage, StageResult("connection_failed"))
        )
        raise
    emit_worker_event(terminal_worker_event(stage, result))


def _run_stages(state: _NamedPipeState, stage: ServingStage) -> StageResult:
    """Run the read, pipeline, and reply stages in order.

    Returns
    -------
    StageResult
        How the worker's stages ended.
    """
    try:
        raw = state._read_request(stage.handle, stage.deadline)
    except PipeMessageTooLargeError as exc:
        # The limit trips before any envelope is parsed, so no correlation id
        # exists; only the byte count is reported, never the bytes.
        report_connection(
            ConnectionReport(
                "read_size_rejected",
                "MessageTooLargeError",
                message_size=exc.received,
            )
        )
        return StageResult("read_size_rejected", exc.received)
    except PipeReadCancelled as exc:
        return _read_cancellation_result(exc, stage)
    except state._backend.error as exc:
        peer_closed = is_peer_close(exc)
        if not peer_closed:
            logger.exception("Named pipe handler failed")
        report_connection(
            ConnectionReport(
                "receive_closed",
                "peer_closed" if peer_closed else "transport_error",
                stage.started,
            )
        )
        return StageResult("connection_failed")

    if raw is None or raw == b"":
        # An empty request is a peer close, exactly as it is on Unix.
        report_connection(
            ConnectionReport("receive_closed", "peer_closed", stage.started)
        )
        return StageResult("connection_failed")
    return _reply_stage_result(state, stage, raw)


def _read_cancellation_result(
    exc: PipeReadCancelled, stage: ServingStage
) -> StageResult:
    """Translate a cancelled read into a connection event and stage result.

    A deadline expiry is the connection's own fate and is reported as a
    timeout. A server stop is the server ending the worker, not something the
    peer did, so it is reported only on the worker's lifecycle.

    Returns
    -------
    StageResult
        How the read stage ended.
    """
    if exc.timed_out:
        report_connection(ConnectionReport("receive_timeout", "timeout", stage.started))
        return StageResult("connection_failed")
    return StageResult("server_stopped")


def _reply_stage_result(
    state: _NamedPipeState, stage: ServingStage, raw: bytes
) -> StageResult:
    """Run the shared pipeline and deliver its reply, if one is owed.

    Returns
    -------
    StageResult
        How the pipeline and reply stages ended.
    """
    result = _request_pipeline(state.outer, raw, "named_pipe")
    correlation_id = result.correlation_id
    if result.response_bytes is None:
        # Nothing to deliver, so there is also nothing to confirm.
        report_connection(
            ConnectionReport(
                "receive_closed", "peer_closed", stage.started, correlation_id
            )
        )
        return StageResult("connection_failed")
    try:
        confirmed = state._deliver_reply(
            stage.handle, result.response_bytes, stage.deadline
        )
    except TimeoutError:
        # The reply budget is spent. A stop surfaces the same error, so
        # ``stop_event`` decides whether this was a timeout or a shutdown.
        if state.stop_event.is_set():
            return StageResult("server_stopped")
        report_connection(
            ConnectionReport(
                "response_dropped", "timeout", stage.started, correlation_id
            )
        )
        return StageResult("connection_failed")
    except state._backend.error as exc:
        peer_closed = is_peer_close(exc)
        if not peer_closed:
            logger.exception("Named pipe reply delivery failed")
        category = "peer_closed" if peer_closed else "transport_error"
        report_connection(
            ConnectionReport(
                "response_dropped", category, stage.started, correlation_id
            )
        )
        return StageResult("connection_failed")
    if confirmed:
        return StageResult("none")
    # The client sent more data instead of closing, so nothing confirms that
    # it read the reply.
    report_connection(
        ConnectionReport(
            "response_dropped", "transport_error", stage.started, correlation_id
        )
    )
    return StageResult("connection_failed")


def terminal_worker_event(stage: ServingStage, result: StageResult) -> WorkerEvent:
    """Describe how one admitted worker ended.

    Parameters
    ----------
    stage:
        The connection the worker served.
    result:
        How its stages ended.

    Returns
    -------
    WorkerEvent
        Exactly one terminal worker event: a size rejection, a shutdown
        completion, or a plain completion. Connection outcomes are reported
        separately through the shared connection vocabulary.
    """
    duration_ms = _observability.elapsed_ms(stage.started)
    if result.failure == "read_size_rejected":
        return WorkerEvent(
            "read_size_rejected",
            error_category="PipeMessageTooLargeError",
            message_size=result.message_size,
        )
    if result.failure == "server_stopped":
        return WorkerEvent(
            "completed",
            error_category="ServerStopped",
            duration_ms=duration_ms,
        )
    return WorkerEvent("completed", duration_ms=duration_ms)


__all__ = [
    "ServingStage",
    "StageFailure",
    "StageResult",
    "is_peer_close",
    "report_connection",
    "serve_one_request",
    "terminal_worker_event",
]
