"""Shared lifecycle and callback wiring for both IPC transports."""

from __future__ import annotations

import abc
import dataclasses as dc
import threading
import typing as typ
from pathlib import Path

from cmd_mox._validators import (
    validate_optional_timeout,
    validate_positive_finite_timeout,
)
from cmd_mox.domain import Invocation, PassthroughResult, Response
from cmd_mox.environment import EnvironmentManager

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import TracebackType


class _EnvironmentExporter(typ.Protocol):
    """Export the endpoint and request timeout for one prepared environment."""

    def __call__(self, *, timeout: float) -> None:
        """Export the server's timeout to the prepared environment."""


#: Longest accept-loop poll interval the Unix backend can represent.
#: ``socketserver`` hands the interval to a selector, which converts it to a
#: millisecond timeout held in a C ``int`` and raises :class:`OverflowError`
#: beyond this value. That error would kill the serving thread as soon as it
#: started, so the limit is enforced for both transports rather than leaving a
#: value that only the Windows accept wait, which clamps, could take.
MAX_ACCEPT_TIMEOUT: typ.Final[float] = 0x7FFF_FFFF / 1000


def validate_accept_timeout(value: float | None) -> None:
    """Validate an optional accept-loop poll interval.

    Parameters
    ----------
    value:
        The configured interval in seconds, or ``None`` to derive it.

    Raises
    ------
    TypeError
        If *value* is not a number.
    ValueError
        If *value* is not a positive finite number, or exceeds
        :data:`MAX_ACCEPT_TIMEOUT`, which the Unix accept loop's selector
        cannot represent.
    """  # ruff: ignore[extraneous-docstring-exception] - the delegated validator raises the documented TypeError.
    validate_optional_timeout(value, name="accept_timeout")
    if value is not None and value > MAX_ACCEPT_TIMEOUT:
        msg = (
            f"accept_timeout must not exceed {MAX_ACCEPT_TIMEOUT} seconds; "
            "the Unix accept loop's selector cannot represent a longer wait"
        )
        raise ValueError(msg)


class _ServerLifecycle[BackendT](abc.ABC):
    """Shared lifecycle management for IPC transports."""

    def __init__(
        self,
        socket_path: Path,
        timeout: float,
        accept_timeout: float | None,
    ) -> None:
        """Store the socket path and timeouts.

        ``accept_timeout`` defaults to a tenth of ``timeout``, capped at a
        tenth of a second. It is the accept loop's poll interval, so on Unix it
        also bounds how quickly ``stop()`` is noticed and a large value shuts
        down correspondingly slower. The Windows accept wait is woken by a stop
        event instead, so the interval does not delay shutdown there.
        """
        self.socket_path = Path(socket_path)
        self.timeout = timeout
        self.accept_timeout = accept_timeout or min(0.1, timeout / 10)
        self._server: BackendT | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def __enter__(self) -> typ.Self:
        """Start the backend and return this server for use in a with block."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop the backend on exit, leaving any exception to propagate."""
        self.stop()

    def start(self) -> None:
        """Start the backend transport.

        Raises
        ------
        RuntimeError
            If the backend has already been started.
        """
        with self._lock:
            if self._thread:
                msg = "IPC server already started"
                raise RuntimeError(msg)

            self._prepare_backend_start()
            self._export_environment()
            server, thread = self._create_backend()
            self._server = server
            self._thread = thread

        thread.start()
        self._wait_until_ready()

    def stop(self) -> None:
        """Stop the backend transport.

        A server that never started has no backend to stop, so the transport
        hooks only run once there is something to hand them.
        """
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            self._stop_backend(server)
        if thread is not None:
            thread.join(self.timeout)
        self._post_stop_cleanup()

    @abc.abstractmethod
    def _create_backend(self) -> tuple[BackendT, threading.Thread]:
        """Create the backend server and the thread that will serve it."""

    def _prepare_backend_start(self) -> None:  # ruff: ignore[empty-method-without-abstract-decorator] - base lifecycle hook intentionally has no default implementation
        """Perform any setup required before starting the backend server."""

    def _export_environment(self) -> None:  # ruff: ignore[empty-method-without-abstract-decorator] - base lifecycle hook intentionally has no default implementation
        """Export environment variables for client processes."""

    def _wait_until_ready(self) -> None:  # ruff: ignore[empty-method-without-abstract-decorator] - base lifecycle hook intentionally has no default implementation
        """Wait for the backend server to be ready to accept connections."""

    # ruff: ignore[empty-method-without-abstract-decorator] - base lifecycle hook intentionally has no default implementation
    @staticmethod
    def _stop_backend(server: BackendT) -> None:
        """Stop the backend server instance."""

    def _post_stop_cleanup(self) -> None:  # ruff: ignore[empty-method-without-abstract-decorator] - base lifecycle hook intentionally has no default implementation
        """Perform cleanup after the backend server has stopped."""


@dc.dataclass(slots=True)
class IPCHandlers:
    """Optional callbacks that customize an IPC server's request handling.

    Both callbacks are optional. With neither set, an invocation is answered
    with its command name, and a passthrough result with no handler configured
    raises ``RuntimeError`` inside the dispatcher, which the server then reports
    as a handler error. A bare server is therefore usable for invocation-only
    smoke tests.

    Parameters
    ----------
    handler:
        Called with each validated :class:`~cmd_mox.domain.Invocation` to
        produce its :class:`~cmd_mox.domain.Response`. An :class:`Exception`
        raised inside it is turned into an error response and recorded as a
        handler error, not re-raised to the transport. A :class:`BaseException`
        subclass such as :class:`SystemExit` is not converted and propagates.
    passthrough_handler:
        Called with each :class:`~cmd_mox.domain.PassthroughResult`.

    Examples
    --------
    ``handlers = IPCHandlers(handler=lambda inv: Response(stdout=inv.command))``
    ``IPCHandlers(passthrough_handler=record_and_ack)``
    """

    handler: cabc.Callable[[Invocation], Response] | None = None
    passthrough_handler: cabc.Callable[[PassthroughResult], Response] | None = None


class _BaseIPCServer[BackendT](_ServerLifecycle[BackendT]):
    """Shared handler wiring for IPC transports."""

    def __init__(  # ruff: ignore[too-many-parameters] - one optional exporter extends the existing server constructor
        self,
        socket_path: Path,
        timeout: float = 5.0,
        accept_timeout: float | None = None,
        *,
        handlers: IPCHandlers | None = None,
        environment_exporter: _EnvironmentExporter | None = None,
    ) -> None:
        """Validate the timeouts and store the optional request handlers.

        ``accept_timeout`` is the accept loop's poll interval, not a limit on
        how long a client may take to connect. Raising it makes an idle
        ``stop()`` slower on Unix only: the Windows accept wait is woken by a
        stop event instead. It is derived from ``timeout`` when left as
        ``None``.
        """
        validate_positive_finite_timeout(timeout)
        validate_accept_timeout(accept_timeout)
        super().__init__(Path(socket_path), timeout, accept_timeout)
        handlers = handlers or IPCHandlers()
        self._handler = handlers.handler
        self._passthrough_handler = handlers.passthrough_handler
        self._environment_exporter = environment_exporter

    @staticmethod
    def _dispatch[DispatchArg: (Invocation, PassthroughResult)](
        handler: cabc.Callable[[DispatchArg], Response] | None,
        argument: DispatchArg,
        *,
        default: cabc.Callable[[DispatchArg], Response],
    ) -> Response:
        """Invoke *handler* when provided, otherwise fall back to *default*.

        Handler failures propagate unchanged so that callers observe the
        original exception class rather than a wrapper.

        Returns
        -------
        Response
            The handler's response, or *default*'s response when no handler is
            configured.
        """
        if handler is None:
            return default(argument)
        return handler(argument)

    @staticmethod
    def _default_invocation_response(invocation: Invocation) -> Response:
        """Echo the command name when no handler overrides the behaviour.

        Returns
        -------
        Response
            A response whose stdout is the invoked command name.
        """
        return Response(stdout=invocation.command)

    @staticmethod
    def _raise_unhandled_passthrough(result: PassthroughResult) -> Response:
        """Raise when passthrough results lack a configured handler.

        Raises
        ------
        RuntimeError
            Always, naming the unhandled invocation.
        """
        msg = f"Unhandled passthrough result for {result.invocation_id}"
        raise RuntimeError(msg)

    def _export_environment(self) -> None:
        """Export through the bound environment, falling back for direct servers."""
        if self._environment_exporter is not None:
            self._environment_exporter(timeout=self.timeout)
            return
        env_mgr = EnvironmentManager.get_active_manager()
        if env_mgr is not None:
            env_mgr.export_ipc_environment(timeout=self.timeout)

    def handle_invocation(self, invocation: Invocation) -> Response:
        """Process invocations using the configured handler when available.

        Returns
        -------
        Response
            The configured handler's response or the default echo response.
        """
        return self._dispatch(
            self._handler,
            invocation,
            default=self._default_invocation_response,
        )

    def handle_passthrough_result(self, result: PassthroughResult) -> Response:
        """Handle passthrough results via the configured callback when provided.

        Returns
        -------
        Response
            The callback's acknowledgement response.
        """
        return self._dispatch(
            self._passthrough_handler,
            result,
            default=self._raise_unhandled_passthrough,
        )


class _CallbackServerBase[BackendT](_BaseIPCServer[BackendT]):
    """Constructor shared by the two callback-driven transport adapters.

    :class:`~cmd_mox.ipc.server.CallbackIPCServer` and
    :class:`~cmd_mox.ipc.named_pipe.CallbackNamedPipeServer` add the callback
    signature to the transport they inherit from and differ in nothing else, so
    that signature and its flattening into the base constructor live here
    instead of being restated by each transport.
    """

    # The two callbacks and two timeout keywords are the adapter's contract
    # and are forwarded unchanged to the base constructor; grouping them into
    # a parameter object would fragment every caller's construction site.
    # @codescene(disable:"Excess Number of Function Arguments") 2026-12-11
    def __init__(  # ruff: ignore[too-many-parameters] - the adapter mirrors the base server's surface: two callbacks plus its two timeout keywords
        self,
        socket_path: Path,
        handler: cabc.Callable[[Invocation], Response],
        passthrough_handler: cabc.Callable[[PassthroughResult], Response],
        *,
        timeout: float = 5.0,
        accept_timeout: float | None = None,
        environment_exporter: _EnvironmentExporter | None = None,
    ) -> None:
        """Initialise a callback-driven IPC server.

        The timeouts are the base server's own keywords; validation happens
        once in :meth:`_BaseIPCServer.__init__` after each transport has run
        its platform guard.
        """
        super().__init__(
            socket_path,
            timeout=timeout,
            accept_timeout=accept_timeout,
            handlers=IPCHandlers(
                handler=handler,
                passthrough_handler=passthrough_handler,
            ),
            environment_exporter=environment_exporter,
        )
