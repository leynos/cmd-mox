"""Bounded, dependency-free observability seam for the IPC layer.

Every IPC emitter routed through this module describes *what happened*, never
*what was transferred*. The following are never logged, in any field, by any
emitter:

* command names and command arguments;
* standard input, standard output, and standard error content;
* environment variable names or values;
* socket paths, named-pipe names, and any other filesystem location;
* exception messages, tracebacks, and object ``repr`` output;
* raw request or response payloads.

Any field added to :class:`IPCEvent` in future must be safe for structured
logging and must never contain request content. Dimensions used in counter keys
must come from small closed sets fixed by the source code. Logs may include
sanitized exception class names, but those caller-defined values are not
counter labels.

The seam has no third-party dependencies. It uses the standard library
:mod:`logging` plus in-process counters, so tests can assert on emitted events
through :func:`capture_events` or :func:`counter_snapshot` without an external
metrics collector.

Counters are keyed by :class:`EventKey`. Message kinds and exception class
names remain available in structured logs but are excluded from counter keys,
because callers may add new values. Error categories from the closed backend,
Unix connection, and named-pipe vocabularies retain separate counters. This
keeps the registry bounded while preserving the failure dimensions needed to
diagnose IPC.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses as dc
import logging
import threading
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_LOGGER = logging.getLogger(__name__)

EVENT_MESSAGE: typ.Final[str] = "IPC observability event"

type Transport = typ.Literal["unix", "named_pipe"]
type EventField = str | int | float
type _BackendErrorCategory = typ.Literal[
    "unsupported_platform",
    "windows_unsupported",
    "os_error",
    "runtime_error",
    "type_error",
    "value_error",
]

_BACKEND_ERROR_CATEGORIES: typ.Final[frozenset[str]] = frozenset(
    typ.get_args(_BackendErrorCategory.__value__)
)

#: Terminal state of one connection at a transport-neutral boundary. Both the
#: Unix and named-pipe servers report connections with this closed set, so a
#: record does not have to be interpreted differently per platform.
type ConnectionOutcome = typ.Literal[
    "receive_timeout",
    "receive_closed",
    "response_dropped",
    "read_size_rejected",
    "rejected",
]

#: Bounded failure label for a connection outcome.
#:
#: ``timeout``, ``peer_closed`` and ``transport_error`` are the vocabulary the
#: two transports share for a connection's fate. The remaining labels describe
#: resource refusals that end a connection before it is served, so they are
#: transport-neutral too. These categories are retained in counter keys, which
#: is what keeps a Unix connection timeout distinguishable from a peer close.
type ConnectionErrorCategory = typ.Literal[
    "timeout",
    "peer_closed",
    "transport_error",
    "MessageTooLargeError",
    "ClientLimitReached",
    "ThreadStartFailed",
    "ServerStopping",
]
_CONNECTION_ERROR_CATEGORIES: typ.Final[frozenset[str]] = frozenset(
    typ.get_args(ConnectionErrorCategory.__value__)
)

#: Bounded labels the named-pipe worker reports for its own resource
#: lifecycle. A worker event describes admission and completion, not a
#: connection's fate, so these stay separate from the connection vocabulary.
type _NamedPipeLifecycleCategory = typ.Literal[
    "ClientLimitReached",
    "ThreadStartFailed",
    "ServerStopping",
    "PipeMessageTooLargeError",
    "ServerStopped",
]
_NAMED_PIPE_LIFECYCLE_CATEGORIES: typ.Final[frozenset[str]] = frozenset(
    typ.get_args(_NamedPipeLifecycleCategory.__value__)
)
_COUNTER_ERROR_CATEGORIES: typ.Final[frozenset[str]] = (
    _BACKEND_ERROR_CATEGORIES
    | _CONNECTION_ERROR_CATEGORIES
    | _NAMED_PIPE_LIFECYCLE_CATEGORIES
)


class EventKey(typ.NamedTuple):
    """Bounded dimensions identifying one class of emitted event.

    ``strategy`` is the bounded stdin capture strategy. ``worker_alive`` and
    ``outstanding_workers`` stay out of the key: the first adds no diagnostic
    dimension beyond the outcome, and the second has unbounded cardinality.
    ``message_size`` is likewise excluded, because an exact byte count has
    unbounded cardinality; it is logged but never keyed.
    """

    operation: str
    transport: str | None
    selection_mode: str | None
    outcome: str | None
    cache_name: str | None
    cache_outcome: str | None
    error_category: str | None
    strategy: str | None = None


@dc.dataclass(frozen=True, slots=True)
class IPCEvent:
    """One bounded observability event describing an IPC operation.

    Parameters
    ----------
    operation:
        Dotted name of the operation being reported, e.g. ``"ipc.dispatch"``.
    transport:
        Transport carrying the request, when the emitter knows it.
    kind:
        Wire message kind, e.g. ``"invocation"``.
    outcome:
        Terminal state of the operation, e.g. ``"success"``.
    selection_mode:
        Bounded backend selection, e.g. ``"native"`` or ``"compatibility"``.
    cache_name:
        Bounded cache being observed, when the event describes a cache access.
    cache_outcome:
        Whether the named cache access was a hit or miss.
    error_category:
        Failure label used in structured logs. Counter keys retain only the
        closed backend and named-pipe categories; arbitrary exception class
        names stay in logs and are omitted from counters.
    attempt:
        1-based attempt counter for retried operations.
    duration_ms:
        Measured duration in milliseconds.
    message_size:
        Size in bytes of the message the operation moved.
    correlation_id:
        Opaque identifier shared by the client and server records for one
        request. Never derived from request content.
    strategy:
        Closed-set stdin capture strategy, e.g. ``"poll"`` or ``"fallback"``.
    worker_alive:
        Whether a reader worker was still blocked when the capture ended.
    outstanding_workers:
        Number of abandoned reader workers still registered at that moment.
    """

    operation: str
    transport: Transport | None = None
    kind: str | None = None
    selection_mode: str | None = None
    outcome: str | None = None
    cache_name: str | None = None
    cache_outcome: str | None = None
    error_category: str | None = None
    attempt: int | None = None
    duration_ms: float | None = None
    message_size: int | None = None
    correlation_id: str | None = None
    strategy: str | None = None
    worker_alive: bool | None = None
    outstanding_workers: int | None = None

    def as_extra(self) -> dict[str, EventField]:
        """Render the event as structured logging fields.

        Fields that do not apply to the event are omitted rather than logged
        as ``None``.

        Returns
        -------
        dict[str, str | int | float]
            The bounded fields describing this event.
        """
        fields: dict[str, EventField | None] = {
            "operation": self.operation,
            "transport": self.transport,
            "kind": self.kind,
            "selection_mode": self.selection_mode,
            "outcome": self.outcome,
            "cache_name": self.cache_name,
            "cache_outcome": self.cache_outcome,
            "error_category": self.error_category,
            "attempt": self.attempt,
            "duration_ms": self.duration_ms,
            "message_size": self.message_size,
            "correlation_id": self.correlation_id,
            "strategy": self.strategy,
            "worker_alive": self.worker_alive,
            "outstanding_workers": self.outstanding_workers,
        }
        return {name: value for name, value in fields.items() if value is not None}

    def key(self) -> EventKey:
        """Return the bounded counter key for this event.

        Returns
        -------
        EventKey
            The bounded event dimensions used by the in-process counter.
        """
        counter_error_category = (
            self.error_category
            if self.error_category in _COUNTER_ERROR_CATEGORIES
            else None
        )
        return EventKey(
            self.operation,
            self.transport,
            self.selection_mode,
            self.outcome,
            self.cache_name,
            self.cache_outcome,
            counter_error_category,
            self.strategy,
        )


_LOCK: typ.Final[threading.Lock] = threading.Lock()
_COUNTERS: typ.Final[collections.Counter[EventKey]] = collections.Counter()
_CAPTURES: typ.Final[list[list[IPCEvent]]] = []


def emit(
    event: IPCEvent,
    *,
    logger: logging.Logger | None = None,
    extra: cabc.Mapping[str, EventField] | None = None,
    message: str = EVENT_MESSAGE,
) -> None:
    """Log *event* at INFO and count it in the in-process registry.

    Parameters
    ----------
    event:
        The bounded event to emit.
    logger:
        Logger to log through, so records stay attributed to the module whose
        behaviour they describe. Defaults to this module's logger.
    extra:
        Additional bounded fields the caller has already vetted against the
        never-log list. They are merged into the structured record but do not
        affect the counter key.
    message:
        Fixed log message. It must never interpolate event data.
    """
    fields = event.as_extra()
    if extra:
        fields.update(extra)
    (logger or _LOGGER).info(message, extra=fields)
    with _LOCK:
        _COUNTERS[event.key()] += 1
        for buffer in _CAPTURES:
            buffer.append(event)


def counter_snapshot() -> dict[EventKey, int]:
    """Return a copy of the in-process event counters.

    Returns
    -------
    dict[EventKey, int]
        Emission counts keyed by bounded event class.
    """
    with _LOCK:
        return dict(_COUNTERS)


def reset_counters() -> None:
    """Clear the in-process event counters."""
    with _LOCK:
        _COUNTERS.clear()


@contextlib.contextmanager
def capture_events() -> cabc.Iterator[list[IPCEvent]]:
    """Collect events emitted while the context is active.

    The yielded list is appended to as events are emitted, so tests can assert
    on emissions without an external metrics collector.

    Yields
    ------
    list[IPCEvent]
        The live buffer of captured events.
    """
    buffer: list[IPCEvent] = []
    with _LOCK:
        _CAPTURES.append(buffer)
    try:
        yield buffer
    finally:
        with _LOCK:
            _CAPTURES.remove(buffer)


def elapsed_ms(started: float) -> float:
    """Return milliseconds elapsed since the *started* monotonic reading.

    Parameters
    ----------
    started:
        A :func:`time.perf_counter` reading taken when the operation began.

    Returns
    -------
    float
        Elapsed duration in milliseconds.
    """
    return (time.perf_counter() - started) * 1000.0


__all__ = [
    "EVENT_MESSAGE",
    "EventField",
    "EventKey",
    "IPCEvent",
    "Transport",
    "capture_events",
    "counter_snapshot",
    "elapsed_ms",
    "emit",
    "reset_counters",
]
