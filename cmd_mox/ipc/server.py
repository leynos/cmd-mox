"""Unix domain socket IPC server for CmdMox shims."""

from __future__ import annotations

import contextlib
import errno
import logging
import socketserver
import threading
import time
import typing as typ
from functools import cache, partial

from . import _lifecycle, _observability
from ._connection_events import (
    ConnectionErrorCategory,
    ConnectionReport,
    connection_reporter,
)
from ._dispatch import _request_pipeline
from ._lifecycle import IPCHandlers
from ._limits import (
    MAX_ACTIVE_CLIENTS,
    MAX_MESSAGE_SIZE,
    MessageTooLargeError,
    acquire_client_slot,
)
from ._unix_server_base import _selection_mode, resolve_unix_server_base
from .deadline import compute_deadline, remaining
from .socket_utils import (
    ReadOptions,
    cleanup_stale_socket,
    read_until_eof,
    wait_for_socket,
)

logger = logging.getLogger(__name__)
_CLIENT_DISCONNECT_ERRNOS = frozenset({
    errno.EPIPE,
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.ENOTCONN,
})

_emit_connection_outcome = connection_reporter(logger, "unix")


def _connection_error_category(
    error: OSError,
) -> ConnectionErrorCategory:
    """Map socket exceptions to the shared connection category.

    Returns
    -------
    ConnectionErrorCategory
        ``timeout`` for a spent budget, ``peer_closed`` when the client went
        away, and ``transport_error`` for any other socket failure.
    """
    match error:
        case TimeoutError():
            return "timeout"
        case ConnectionError():
            return "peer_closed"
        case OSError(errno=disconnect_errno) if disconnect_errno in (
            _CLIENT_DISCONNECT_ERRNOS
        ):
            # ENOTCONN and ECONNABORTED are not ConnectionError subclasses, but
            # they still mean the client has gone away, matching the reply
            # handler's own disconnect test.
            return "peer_closed"
        case _:
            return "transport_error"


if typ.TYPE_CHECKING:
    import socket
    from pathlib import Path

    from ._limits import ClientSlot
    from ._observability import _BackendErrorCategory as _ErrorCategory
    from ._unix_server_base import _SelectionMode


BACKEND_SELECTION_OPERATION: typ.Final[str] = "ipc.backend_selection"


class _CacheInfo(typ.Protocol):
    """Structural view of the statistics reported by a ``functools`` cache."""

    @property
    def hits(self) -> int:
        """Cumulative number of cache hits recorded so far."""


type _CacheName = typ.Literal["unix_server_base", "inner_server_class"]
type _CacheOutcome = typ.Literal["hit", "miss"]
type _BackendOutcome = typ.Literal[
    "selected",
    "resolution_failed",
    "cache_access",
    "backend_construction_failed",
    "windows_rejected",
]


class _CacheObservation(typ.NamedTuple):
    """Bounded cache name and hit-or-miss outcome for one backend event."""

    name: _CacheName
    outcome: _CacheOutcome


class _InnerServerClass(typ.Protocol):
    """Callable generated server class with its bounded platform selection."""

    _cmd_mox_selection_mode: _SelectionMode

    def __call__(self, socket_path: Path, outer: IPCServer) -> socketserver.BaseServer:
        """Create one transport backend for *outer*."""
        ...


_UNIX_SERVER_BASE_CACHE_LOCK: typ.Final[threading.Lock] = threading.Lock()
_INNER_SERVER_CLASS_CACHE_LOCK: typ.Final[threading.Lock] = threading.Lock()


def _emit_backend_event(
    selection_mode: _SelectionMode,
    outcome: _BackendOutcome,
    cache: _CacheObservation,
    error_category: _ErrorCategory | None = None,
) -> None:
    """Emit a backend event whose dimensions come from fixed local choices."""
    _observability.emit(
        _observability.IPCEvent(
            operation=BACKEND_SELECTION_OPERATION,
            transport="unix",
            selection_mode=selection_mode,
            outcome=outcome,
            cache_name=cache.name,
            cache_outcome=cache.outcome,
            error_category=error_category,
        )
    )


def _cache_outcome(before: _CacheInfo, after: _CacheInfo) -> _CacheOutcome:
    """Classify a cache access from its bounded hit counter.

    Returns
    -------
    _CacheOutcome
        Whether the access found a previously cached value.
    """
    return "hit" if after.hits > before.hits else "miss"


def _resolve_unix_server_base_for_inner_server() -> tuple[
    type[socketserver.BaseServer], _SelectionMode
]:
    """Resolve the cached Unix server base and its bounded selection mode.

    Returns
    -------
    tuple[type[socketserver.BaseServer], _SelectionMode]
        The selected base and its bounded platform mode.

    """
    with _UNIX_SERVER_BASE_CACHE_LOCK:
        base_server = resolve_unix_server_base()
    selection_mode = _selection_mode(base_server)
    return base_server, selection_mode


def _inner_server_cls_for_backend() -> tuple[
    _InnerServerClass,
    _CacheOutcome,
    _CacheOutcome,
]:
    """Return the cached server class and its bounded cache outcomes.

    Returns
    -------
    tuple[_InnerServerClass, _CacheOutcome, _CacheOutcome]
        The cached class, its cache outcome, and the base-class cache outcome.
    """
    with _INNER_SERVER_CLASS_CACHE_LOCK:
        before = _inner_server_cls.cache_info()
        base_before = resolve_unix_server_base.cache_info()
        inner_server_cls = _inner_server_cls()
        after = _inner_server_cls.cache_info()
        base_after = resolve_unix_server_base.cache_info()

    cache_outcome = _cache_outcome(before, after)
    base_cache_outcome = _cache_outcome(base_before, base_after)
    return inner_server_cls, cache_outcome, base_cache_outcome


def _backend_error_category(
    error: Exception, selection_mode: _SelectionMode
) -> _ErrorCategory:
    """Map a construction failure to a bounded category, never its message.

    Returns
    -------
    _ErrorCategory
        A fixed error category suitable for structured logs and counters.

    Raises
    ------
    AssertionError
        If a new exception type reaches this deliberately closed mapping.
    """
    match selection_mode, error:
        case "windows_unsupported", _:
            return "windows_unsupported"
        case _, OSError():
            return "os_error"
        case _, RuntimeError():
            return "runtime_error"
        case _, TypeError():
            return "type_error"
        case _, ValueError():
            return "value_error"
        case _:
            msg = "Unexpected backend construction error type"
            raise AssertionError(msg) from error


class IPCServer(_lifecycle._BaseIPCServer[socketserver.BaseServer]):
    """Serve CmdMox shim requests over a Unix domain socket.

    Use this as a context manager: entering starts the socket backend and
    leaves it ready for shim clients, exiting stops it and removes the socket
    file. Each accepted connection is served on its own daemon thread and may
    hold a request for at most one connection budget, shared by the request
    read and the reply delivery.

    Parameters
    ----------
    socket_path:
        Filesystem path the server binds and the shim clients connect to. A
        stale socket file at this path is removed before binding.
    timeout:
        Per-connection budget in seconds. It bounds the request read and the
        reply delivery together, so a client cannot renew it by reading slowly
        at either end. It is also the ceiling on how long ``stop()`` waits for
        an active worker.
    accept_timeout:
        Accept loop poll interval in seconds, or ``None`` to derive it as a
        tenth of ``timeout`` capped at 0.1 s. It is *not* a limit on how long a
        client may take to connect: on Unix it only bounds how quickly an idle
        ``stop()`` is noticed.
    handlers:
        Optional invocation and passthrough callbacks. When omitted, an
        invocation is answered with its command name and a passthrough result
        with no handler raises.

    Raises
    ------
    TypeError
        If *timeout* or *accept_timeout* is not a number.
    ValueError
        If *timeout* is not positive and finite, or *accept_timeout* is not
        positive and finite or exceeds the Unix selector's representable wait.

    Notes
    -----
    The request read has a fixed 8 MiB size limit and at most 64 clients are
    served at once; a 65th connection is closed without a response frame.
    ``stop()`` shuts the accept loop down by poll interval rather than with a
    hard total bound. It joins the serving thread for up to *timeout* seconds
    and then abandons it; request threads are daemon threads that nothing joins,
    so an in-flight request may still run after ``stop()`` returns.

    Examples
    --------
    ``with IPCServer(Path("/tmp/cmox.sock")) as server: ...``
    ``server = IPCServer(path, timeout=10.0, accept_timeout=0.5)``
    """

    def _prepare_backend_start(self) -> None:
        """Remove any stale socket file so the backend can bind the path."""
        cleanup_stale_socket(self.socket_path)

    def _create_backend(self) -> tuple[socketserver.BaseServer, threading.Thread]:
        """Build the cached Unix socket backend and its daemon thread.

        ``accept_timeout`` is passed to :meth:`socketserver.BaseServer.serve_forever`
        as its poll interval. It bounds how long ``stop()`` waits for the
        serving thread to notice the shutdown, not how long a client may take
        to connect.

        Returns
        -------
        tuple[socketserver.BaseServer, threading.Thread]
            The server instance and its daemon serving thread.

        Raises
        ------
        OSError
            If the socket backend cannot bind or initialize.
        RuntimeError
            If Unix sockets are unsupported on this platform.
        TypeError
            If the selected backend receives invalid constructor arguments.
        ValueError
            If the backend rejects its constructor configuration.
        """
        try:
            inner_server_cls, cache_outcome, base_cache_outcome = (
                _inner_server_cls_for_backend()
            )
        except RuntimeError:
            # Failed resolutions are not retained by functools.cache.
            _emit_backend_event(
                "unsupported_platform",
                "resolution_failed",
                _CacheObservation("unix_server_base", "miss"),
                "unsupported_platform",
            )
            raise

        selection_mode = inner_server_cls._cmd_mox_selection_mode
        if cache_outcome == "miss" and selection_mode in {"native", "compatibility"}:
            _emit_backend_event(
                selection_mode,
                "selected",
                _CacheObservation("unix_server_base", base_cache_outcome),
            )
        _emit_backend_event(
            selection_mode,
            "cache_access",
            _CacheObservation("inner_server_class", cache_outcome),
        )
        try:
            server = inner_server_cls(self.socket_path, self)
            # The poll interval is the only knob that makes the accept loop
            # notice a shutdown: assigning ``server.timeout`` looked similar
            # but never reached the loop's ``select`` call.
            thread = threading.Thread(
                target=server.serve_forever,
                args=(self.accept_timeout,),
                daemon=True,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            outcome = (
                "windows_rejected"
                if selection_mode == "windows_unsupported"
                else "backend_construction_failed"
            )
            _emit_backend_event(
                selection_mode,
                outcome,
                _CacheObservation("inner_server_class", cache_outcome),
                _backend_error_category(error, selection_mode),
            )
            raise
        return server, thread

    def _wait_until_ready(self) -> None:
        """Wait until the socket file is ready or the timeout elapses."""
        wait_for_socket(self.socket_path, self.timeout)

    @staticmethod
    def _stop_backend(server: socketserver.BaseServer) -> None:
        """Shut down the socket server and close its listening socket."""
        server.shutdown()
        server.server_close()

    def _post_stop_cleanup(self) -> None:
        """Remove the socket file after stopping, ignoring removal errors."""
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()


class CallbackIPCServer(
    _lifecycle._CallbackServerBase[socketserver.BaseServer], IPCServer
):
    """Serve shim requests over a Unix socket, answering with callbacks.

    This is :class:`IPCServer` with the two handler callbacks hoisted into the
    constructor instead of an :class:`~cmd_mox.ipc.IPCHandlers` value, so a
    caller can hand it a function and a passthrough callback directly.

    Parameters
    ----------
    socket_path:
        Filesystem path the server binds and the shim clients connect to.
    handler:
        Called with each validated :class:`~cmd_mox.domain.Invocation` to
        produce its :class:`~cmd_mox.domain.Response`. It is not wrapped, so a
        failure inside it propagates to the client as a handler error response.
    passthrough_handler:
        Called with each :class:`~cmd_mox.domain.PassthroughResult`.
    timeout:
        Per-connection budget in seconds, shared by the request read and the
        reply delivery. See :class:`IPCServer`.
    accept_timeout:
        Accept loop poll interval in seconds, or ``None`` to derive it. See
        :class:`IPCServer`.

    Raises
    ------
    TypeError
        If a timeout is not a number.
    ValueError
        If a timeout is outside its documented range.

    Examples
    --------
    ``CallbackIPCServer(path, handle_invocation, handle_passthrough)``
    ``CallbackIPCServer(path, handler, passthrough, timeout=10.0)``
    """


class _IPCHandler(socketserver.StreamRequestHandler):
    """Handle a single shim connection."""

    def setup(self) -> None:
        """Start the connection's one budget before reading begins.

        The request read and the reply write share this deadline, so a client
        cannot extend the connection by reading slowly at either end.
        """
        self._clock = time.monotonic
        self._connection_deadline = compute_deadline(
            self.server.outer.timeout,  # type: ignore[attr-defined, ty:unresolved-attribute]
            clock=self._clock,
        )
        super().setup()

    def _read_request_payload(self) -> bytes:
        """Read through EOF without renewing the accepted connection budget.

        Returns
        -------
        bytes
            The request payload received before the connection reaches EOF.
        """
        return read_until_eof(
            self.request,
            self._connection_deadline,
            ReadOptions(
                max_bytes=MAX_MESSAGE_SIZE,
                remaining_time=partial(remaining, clock=self._clock),
            ),
        )

    def handle(self) -> None:
        """Handle one Unix connection and record bounded failure events."""
        started = time.perf_counter()
        raw = _read_request_or_report(self, started)
        if raw is None:
            return
        result = _request_pipeline(self.server.outer, raw, "unix")  # type: ignore[attr-defined, ty:unresolved-attribute]
        if result.response_bytes is None:
            _emit_connection_outcome(
                ConnectionReport(
                    "receive_closed",
                    "peer_closed",
                    started,
                    result.correlation_id,
                )
            )
            return
        _deliver_reply(self, result.response_bytes, result.correlation_id, started)


def _read_request_or_report(handler: _IPCHandler, started: float) -> bytes | None:
    """Read the request, reporting the outcome when the read fails.

    Returns
    -------
    bytes | None
        The request payload, or ``None`` once a refusal or failure has been
        reported and the connection must close without a reply.
    """
    try:
        return handler._read_request_payload()
    except MessageTooLargeError as exc:
        # The payload is already dropped, so only its size is safe to report.
        # Returning without a response closes the connection, and the client
        # sees EOF rather than a misleading error frame.
        _emit_connection_outcome(
            ConnectionReport(
                "read_size_rejected",
                "MessageTooLargeError",
                started,
                message_size=exc.received,
            )
        )
        logger.info("IPC request rejected for exceeding the size limit")
        return None
    except TimeoutError:
        _emit_connection_outcome(
            ConnectionReport("receive_timeout", "timeout", started)
        )
        logger.info("IPC connection timed out while receiving request")
        return None
    except OSError as exc:
        _emit_connection_outcome(
            ConnectionReport("receive_closed", _connection_error_category(exc), started)
        )
        logger.info("IPC connection closed while receiving request")
        return None


def _deliver_reply(
    handler: _IPCHandler,
    payload: bytes,
    correlation_id: str | None,
    started: float,
) -> None:
    """Write *payload* within the connection budget, recording a drop."""
    try:
        # Re-draw the connection budget around each blocking reply step so a
        # stalled reader cannot renew it mid-reply.
        handler.request.settimeout(
            remaining(handler._connection_deadline, clock=handler._clock)
        )
        handler.wfile.write(payload)
        handler.request.settimeout(
            remaining(handler._connection_deadline, clock=handler._clock)
        )
        handler.wfile.flush()
    except TimeoutError:
        # The reply budget is spent. A second error reply would need the same
        # socket the client is no longer reading, so drop it instead.
        _emit_connection_outcome(
            ConnectionReport(
                "response_dropped",
                "timeout",
                started,
                correlation_id,
            )
        )
        logger.info("IPC connection timed out while replying")
    except OSError as exc:
        _emit_connection_outcome(
            ConnectionReport(
                "response_dropped",
                _connection_error_category(exc),
                started,
                correlation_id,
            )
        )
        if exc.errno in _CLIENT_DISCONNECT_ERRNOS:
            logger.debug("IPC client disconnected before reply was written")
        else:
            # Keep the failure visible without exposing exception details.
            logger.log(logging.ERROR, "IPC reply write failed")


@cache
def _inner_server_cls() -> _InnerServerClass:
    """Build the transport server class after resolving its platform base.

    Returns
    -------
    _InnerServerClass
        The inner server class configured for this platform.

    Notes
    -----
    A ``RuntimeError`` from platform base resolution propagates to the caller.
    """
    base_server, selection_mode = _resolve_unix_server_base_for_inner_server()
    # Any is needed because the class base is selected at runtime; the resolver
    # guarantees that the value subclasses ``socketserver.BaseServer``.
    base_server = typ.cast("typ.Any", base_server)

    class _InnerServer(base_server):
        """Threaded Unix stream server passing requests to :class:`IPCServer`."""

        _cmd_mox_selection_mode = selection_mode

        def __init__(self, socket_path: Path, outer: IPCServer) -> None:
            """Bind the server to its path and public IPC handler owner."""
            self.outer = outer
            self._slots_lock = threading.Lock()
            self._slots: dict[socket.socket, ClientSlot] = {}
            # A fresh semaphore per backend keeps a restarted server's permits
            # independent of any worker that outlived the previous instance.
            self._admission = threading.BoundedSemaphore(MAX_ACTIVE_CLIENTS)
            super().__init__(str(socket_path), _IPCHandler)
            self.daemon_threads = True

        def process_request(
            self, request: socket.socket, client_address: object
        ) -> None:
            """Admit *request* within the concurrency bound, or refuse it."""
            slot = acquire_client_slot(self._admission)
            if slot is None:
                _emit_connection_outcome(
                    ConnectionReport("rejected", "ClientLimitReached")
                )
                self.shutdown_request(request)
                return
            with self._slots_lock:
                self._slots[request] = slot
            try:
                super().process_request(request, client_address)
            except BaseException:
                # No worker was started, so nothing else will return this
                # permit; the accept loop still closes the request socket.
                self._release_request_slot(request)
                _emit_connection_outcome(
                    ConnectionReport("rejected", "ThreadStartFailed")
                )
                raise

        def shutdown_request(self, request: socket.socket) -> None:
            """Close *request*, always returning its admission permit."""
            try:
                super().shutdown_request(request)
            finally:
                self._release_request_slot(request)

        def _release_request_slot(self, request: socket.socket) -> None:
            """Return the permit attached to *request*, if one is still held."""
            with self._slots_lock:
                slot = self._slots.pop(request, None)
            if slot is not None:
                slot.release()

    return typ.cast(
        "_InnerServerClass",
        _InnerServer,
    )


__all__ = [
    "CallbackIPCServer",
    "IPCHandlers",
    "IPCServer",
]
