"""Lifetime bounds and bounded worker events for the named-pipe transport.

This module holds the client-lifetime limit and the vocabulary used to report
worker transitions through the observability seam. The concurrency and
message-size bounds themselves are transport-neutral and live in
:mod:`cmd_mox.ipc._limits`; they are re-exported here so existing named-pipe
imports keep working. Deadline arithmetic lives in
:mod:`cmd_mox.ipc.deadline` so every transport shares one contract. This
module deliberately imports no ``pywin32`` module, so it is importable and
testable on any platform.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import typing as typ

from . import _observability
from ._limits import MAX_ACTIVE_CLIENTS, ClientSlot, acquire_client_slot
from .deadline import remaining_or_none

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import threading

#: Operation name for every bounded event emitted by a named-pipe worker.
#:
#: Worker events describe a worker's own resource lifetime: it was admitted, it
#: was refused, or it completed. A connection's fate — a timeout, a peer close,
#: a dropped reply — is reported separately under
#: :data:`cmd_mox.ipc._connection_events.CONNECTION_OPERATION`, so both
#: transports share one vocabulary for it.
WORKER_OPERATION: typ.Final[str] = "ipc.named_pipe.worker"

# Worker events describe cmd_mox.ipc.named_pipe behaviour, so they are logged
# through that module's logger rather than this helper module's. Naming the
# logger explicitly avoids importing the transport, which would be circular.
_WORKER_LOGGER: typ.Final[logging.Logger] = logging.getLogger("cmd_mox.ipc.named_pipe")

type WorkerOutcome = typ.Literal[
    "admitted", "rejected", "completed", "read_size_rejected"
]

#: Bounded labels for a refused admission. They are also connection
#: categories, so a refusal is comparable with the Unix transport's.
type WorkerRefusalCategory = typ.Literal[
    "ClientLimitReached", "ThreadStartFailed", "ServerStopping"
]


@dc.dataclass(frozen=True, slots=True)
class WorkerEvent:
    """Bounded metadata describing one named-pipe worker transition.

    Only closed-set labels and numeric measurements may appear here; payloads,
    pipe names, and exception messages are never recorded. No correlation
    identifier is carried, because a worker never parses the request envelope
    itself. The correlated dispatch record is emitted separately by
    :func:`cmd_mox.ipc._server_core._request_pipeline`.

    Parameters
    ----------
    outcome:
        Worker transition: admitted, refused, completed, or size-rejected.
    error_category:
        Closed-set failure label, set when the worker ended on a refusal, a
        shutdown, or an oversize request.
    duration_ms:
        Measured worker lifetime, set on completion.
    message_size:
        Bytes observed when a read was refused for exceeding the size limit.
    """

    outcome: WorkerOutcome
    error_category: (
        _observability._NamedPipeLifecycleCategory | WorkerRefusalCategory | None
    ) = None
    duration_ms: float | None = None
    message_size: int | None = None


def emit_worker_event(event: WorkerEvent) -> None:
    """Emit *event* through the shared bounded observability seam."""
    _observability.emit(
        _observability.IPCEvent(
            operation=WORKER_OPERATION,
            transport="named_pipe",
            outcome=event.outcome,
            error_category=event.error_category,
            duration_ms=event.duration_ms,
            message_size=event.message_size,
        ),
        logger=_WORKER_LOGGER,
    )


class PipeReadCancelled(Exception):  # ruff: ignore[exception-class-without-error-suffix] - names an internal control-flow signal, not a user-facing error
    """Internal signal that a pending overlapped read was cancelled.

    Attributes
    ----------
    timed_out:
        ``True`` when the per-client read deadline expired, ``False`` when
        server shutdown cancelled the read.
    """

    def __init__(self, *, timed_out: bool) -> None:
        """Record whether the read deadline rather than shutdown cancelled it."""
        super().__init__("named pipe read cancelled")
        self.timed_out = timed_out


def join_threads_before(
    threads: cabc.Iterable[threading.Thread],
    deadline: float,
    *,
    clock: cabc.Callable[[], float] | None = None,
) -> bool:
    """Join every thread in *threads*, stopping once *deadline* passes.

    Parameters
    ----------
    threads:
        The worker threads to join, in the order they should be awaited.
    deadline:
        A :func:`time.monotonic` timestamp bounding the whole sweep.
    clock:
        Clock used to read the current time, defaulting to
        :func:`time.monotonic`. Injecting the owning transport's clock keeps
        the sweep deterministic in tests.

    Returns
    -------
    bool
        Whether every thread's join was attempted before the deadline expired.
    """
    for thread in threads:
        left = remaining_or_none(deadline, clock=clock)
        if left is None:
            return False
        thread.join(left)
    return True


__all__ = [
    "MAX_ACTIVE_CLIENTS",
    "WORKER_OPERATION",
    "ClientSlot",
    "PipeReadCancelled",
    "WorkerEvent",
    "WorkerOutcome",
    "acquire_client_slot",
    "join_threads_before",
]
