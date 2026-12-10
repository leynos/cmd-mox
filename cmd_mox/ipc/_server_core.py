"""Transport-neutral IPC request handling shared by the transports.

This module holds the server lifecycle scaffolding, request parsing, dispatch,
and observability helpers used by both the Unix-socket transport
(:mod:`cmd_mox.ipc.server`) and the Windows named-pipe transport
(:mod:`cmd_mox.ipc.named_pipe`). It deliberately imports neither transport so
that both can depend on it without creating an import cycle.
"""

from __future__ import annotations

import abc
import collections.abc as cabc
import dataclasses as dc
import json
import logging
import threading
import time
import typing as typ
from pathlib import Path

from cmd_mox._correlation import bounded_correlation_id
from cmd_mox._validators import (
    validate_optional_timeout,
    validate_positive_finite_timeout,
)
from cmd_mox.domain import Invocation, PassthroughResult, Response
from cmd_mox.environment import EnvironmentManager

from . import _observability
from .constants import KIND_INVOCATION, KIND_PASSTHROUGH_RESULT
from .json_utils import JSONParseError, decode_json
from .wire import (
    WireFormatError,
    decode_invocation,
    decode_passthrough_result,
    response_to_payload,
)

if typ.TYPE_CHECKING:
    from types import TracebackType

logger = logging.getLogger(__name__)

type _RequestValidator = cabc.Callable[[object], Invocation | PassthroughResult]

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
    """  # ruff: ignore[docstring-extraneous-exception] - the delegated validator raises the documented TypeError.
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
    """Optional callbacks customising :class:`BaseIPCServer` behaviour."""

    handler: cabc.Callable[[Invocation], Response] | None = None
    passthrough_handler: cabc.Callable[[PassthroughResult], Response] | None = None


@dc.dataclass(slots=True)
class TimeoutConfig:
    """Timeout configuration forwarded by :class:`CallbackIPCServer`.

    Attributes
    ----------
    timeout:
        Per-connection budget in seconds, shared by a connection's request
        read and its reply delivery.
    accept_timeout:
        The accept loop's poll interval in seconds; it never limits how long a
        client may take to connect. On Unix it also bounds how long an idle
        ``stop()`` takes, so a larger value shuts down more slowly. On Windows
        ``stop()`` signals the accept wait directly, so the interval does not
        delay shutdown there. ``None`` derives it from ``timeout``.
    """

    timeout: float = 5.0
    accept_timeout: float | None = None

    def __post_init__(self) -> None:
        """Validate timeout values to catch misconfiguration early."""
        validate_positive_finite_timeout(self.timeout)
        validate_accept_timeout(self.accept_timeout)


def _callback_wiring(
    handler: cabc.Callable[[Invocation], Response],
    passthrough_handler: cabc.Callable[[PassthroughResult], Response],
    timeouts: TimeoutConfig | None,
) -> tuple[float, float | None, IPCHandlers]:
    """Derive the base-server arguments from a callback server's inputs.

    The Unix and named-pipe callback helpers are both thin adapters that pair
    two handlers into :class:`IPCHandlers` and flatten :class:`TimeoutConfig`
    into the base constructor's keyword arguments, so the flattening lives
    here rather than being restated by each transport.

    Returns
    -------
    tuple[float, float | None, IPCHandlers]
        Connection timeout, accept timeout, and the paired handlers.
    """
    bindings = timeouts or TimeoutConfig()
    return (
        bindings.timeout,
        bindings.accept_timeout,
        IPCHandlers(handler=handler, passthrough_handler=passthrough_handler),
    )


class _BaseIPCServer[BackendT](_ServerLifecycle[BackendT]):
    """Shared handler wiring for IPC transports."""

    def __init__(
        self,
        socket_path: Path,
        timeout: float = 5.0,
        accept_timeout: float | None = None,
        *,
        handlers: IPCHandlers | None = None,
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
        """Export the IPC socket and timeout to the active environment, if any."""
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

    def __init__(
        self,
        socket_path: Path,
        handler: cabc.Callable[[Invocation], Response],
        passthrough_handler: cabc.Callable[[PassthroughResult], Response],
        *,
        timeouts: TimeoutConfig | None = None,
    ) -> None:
        """Initialise a callback-driven IPC server."""
        timeout, accept_timeout, handlers = _callback_wiring(
            handler, passthrough_handler, timeouts
        )
        super().__init__(
            socket_path,
            timeout=timeout,
            accept_timeout=accept_timeout,
            handlers=handlers,
        )


type _RequestProcessor = typ.Literal["handle_invocation", "handle_passthrough_result"]
type _DispatchOutcome = typ.Literal[
    "success", "invalid_request", "rejection_frame", "handler_error"
]

_REQUEST_HANDLERS: dict[str, tuple[_RequestValidator, _RequestProcessor]] = {
    KIND_INVOCATION: (decode_invocation, "handle_invocation"),
    KIND_PASSTHROUGH_RESULT: (
        decode_passthrough_result,
        "handle_passthrough_result",
    ),
}


DISPATCH_OPERATION: typ.Final[str] = "ipc.dispatch"
_DISPATCH_MESSAGE: typ.Final[str] = "IPC dispatch outcome"

# Envelope fields wrap the model body on the wire and are stripped before
# validation; passing them to ``Invocation``/``PassthroughResult`` would raise
# ``TypeError`` and reject every request.
_ENVELOPE_FIELDS: typ.Final[frozenset[str]] = frozenset({"kind", "correlation_id"})


@dc.dataclass(slots=True)
class ParsedRequest:
    """Parsed request containing payload and dispatch metadata.

    ``payload`` holds only the model body: the ``kind`` and ``correlation_id``
    envelope fields are stripped during parsing and surfaced as attributes.
    """

    payload: dict[str, typ.Any]
    kind: str
    validator: _RequestValidator
    processor: _RequestProcessor
    correlation_id: str | None = None

    def validate(self) -> Invocation | PassthroughResult:
        """Run the validator associated with this request payload.

        Returns
        -------
        Invocation or PassthroughResult
            The validated request object.

        Raises
        ------
        WireFormatError
            If the payload does not match the model selected by its kind.
        """  # ruff: ignore[docstring-extraneous-exception] - the selected decoder raises this caller-visible failure.
        return self.validator(self.payload)


def _decode_payload(raw: bytes) -> dict[str, typ.Any] | None:
    """Decode raw request bytes into a mapping, logging malformed input once.

    Returns
    -------
    dict[str, typ.Any] or None
        The decoded payload, or ``None`` when *raw* is not a JSON mapping.
    """
    if raw == b"":
        logger.info("IPC connection closed before request was received")
        return None

    try:
        payload = decode_json(raw)
    except JSONParseError:
        # Parse failures include invalid UTF-8, duplicate keys, oversized
        # integers, and excessive nesting. All are bounded rejections.
        logger.error("IPC received malformed JSON")  # ruff: ignore[error-instead-of-exception] - decode-error messages embed a snippet of the untrusted payload, so the traceback must not be logged
        return None

    if not isinstance(payload, dict):
        logger.error("IPC payload is not a mapping")
        return None
    return payload


def _extract_correlation_id(payload: dict[str, typ.Any]) -> str | None:
    """Return the bounded ``correlation_id`` envelope field, if usable.

    Returns
    -------
    str or None
        The identifier, or ``None`` when absent, empty, over-long, or not a
        string. No server-side substitute is manufactured.
    """
    return bounded_correlation_id(payload.get("correlation_id"))


def _parse_payload(raw: bytes) -> ParsedRequest | None:
    """Split a raw request into its envelope metadata and model body.

    The ``kind`` and ``correlation_id`` envelope fields are removed from the
    body so the model constructors only ever see their own fields.

    Returns
    -------
    ParsedRequest or None
        The parsed request, or ``None`` when the payload is undecodable or
        names an unknown kind.
    """
    payload = _decode_payload(raw)
    if payload is None:
        return None

    kind = str(payload.get("kind", KIND_INVOCATION))
    handler_entry = _REQUEST_HANDLERS.get(kind)
    if handler_entry is None:
        logger.error("Unknown IPC payload kind")
        return None

    body = {key: value for key, value in payload.items() if key not in _ENVELOPE_FIELDS}
    validator, processor = handler_entry
    return ParsedRequest(
        payload=body,
        kind=kind,
        validator=validator,
        processor=processor,
        correlation_id=_extract_correlation_id(payload),
    )


def _encode_response(response: Response) -> bytes:
    """Serialize a response to UTF-8 JSON bytes for the wire."""
    return json.dumps(response_to_payload(response)).encode("utf-8")


@dc.dataclass(slots=True)
class _DispatchRecord:
    """Bounded metadata describing one IPC dispatch outcome.

    Every field is safe to log: nothing derived from request payloads, command
    arguments, standard streams, environments, socket paths, or exception
    messages may be added here.
    """

    kind: str
    request: Invocation | PassthroughResult | None
    outcome: _DispatchOutcome
    duration_ms: float
    error_category: str | None = None
    correlation_id: str | None = None
    transport: _observability.Transport | None = None

    def to_event(self) -> _observability.IPCEvent:
        """Render the record as a shared observability event.

        Returns
        -------
        _observability.IPCEvent
            The bounded event describing this dispatch.
        """
        return _observability.IPCEvent(
            operation=DISPATCH_OPERATION,
            transport=self.transport,
            kind=self.kind,
            outcome=self.outcome,
            error_category=self.error_category,
            duration_ms=self.duration_ms,
            correlation_id=self.correlation_id,
        )

    def extra_fields(self) -> dict[str, str | int | float]:
        """Return bounded fields the shared event does not model.

        Returns
        -------
        dict[str, str | int | float]
            The passthrough-only invocation identifier, when one exists and is
            within the length bound.
        """
        # Invocation requests carry no server-assigned identifier, so only
        # passthrough results contribute one; never manufacture a substitute.
        # The value is client-supplied, so it passes the same length bound as
        # the envelope identifier and is omitted when it fails.
        if isinstance(self.request, PassthroughResult):
            invocation_id = bounded_correlation_id(self.request.invocation_id)
            if invocation_id is not None:
                return {"invocation_id": invocation_id}
        return {}


def _emit_dispatch_outcome(record: _DispatchRecord) -> None:
    """Emit bounded metadata for one IPC dispatch outcome."""
    _observability.emit(
        record.to_event(),
        logger=logger,
        extra=record.extra_fields(),
        message=_DISPATCH_MESSAGE,
    )


def _resolve_correlation_id(
    parsed: ParsedRequest, obj: Invocation | PassthroughResult | None
) -> str | None:
    """Return the identifier correlating this dispatch with the client record.

    Older shims omit the envelope field, so fall back to the validated model's
    ``invocation_id`` when it has one and omit the dimension otherwise. The
    fallback is bounded exactly like the envelope field, so a client cannot
    smuggle an unbounded string into the record by omitting the envelope.

    Returns
    -------
    str or None
        The correlation identifier, or ``None`` when none is available.
    """
    if parsed.correlation_id is not None:
        return parsed.correlation_id
    return bounded_correlation_id(getattr(obj, "invocation_id", None))


@dc.dataclass(frozen=True, slots=True)
class _RequestResult:
    """Encoded response and bounded request metadata for a transport."""

    response_bytes: bytes | None
    correlation_id: str | None


def _rejection_record(
    parsed: ParsedRequest | None,
    started: float,
    transport: _observability.Transport | None,
) -> _DispatchRecord:
    """Build bounded metadata for a rejected request without emitting it.

    Returns
    -------
    _DispatchRecord
        Bounded metadata describing the rejection.
    """
    is_parse_error = parsed is None
    kind = parsed.kind if parsed is not None else "unknown"
    correlation_id = parsed.correlation_id if parsed is not None else None
    return _DispatchRecord(
        kind=kind,
        request=None,
        outcome="rejection_frame" if is_parse_error else "invalid_request",
        duration_ms=_observability.elapsed_ms(started),
        error_category=("RequestParseError" if is_parse_error else "ValidationError"),
        correlation_id=correlation_id,
        transport=transport,
    )


def _rejection_result(parsed: ParsedRequest | None) -> _RequestResult:
    """Build the safe response frame for a rejected request.

    Returns
    -------
    _RequestResult
        The encoded rejection response and its bounded correlation identifier.
    """
    is_parse_error = parsed is None
    correlation_id = parsed.correlation_id if parsed is not None else None
    message = (
        "IPC request could not be parsed"
        if is_parse_error
        else "IPC request payload failed validation"
    )
    return _RequestResult(
        response_bytes=_encode_response(Response(stderr=f"{message}\n", exit_code=1)),
        correlation_id=correlation_id,
    )


def _request_pipeline(
    server: _BaseIPCServer[typ.Any],
    raw: bytes,
    transport: _observability.Transport | None = None,
) -> _RequestResult:
    """Parse, validate, dispatch, and encode an IPC request in order.

    Returns
    -------
    _RequestResult
        The encoded response and its validated correlation identifier, or an
        empty response and no identifier when the connection closed without a
        request.
    """
    # Scope the measurement to the whole pipeline so parsing, validation, and
    # hook execution are all attributed to the dispatch record.
    started = time.perf_counter()
    parsed = _parse_payload(raw)
    if parsed is None:
        if raw == b"":
            return _RequestResult(response_bytes=None, correlation_id=None)
        _emit_dispatch_outcome(_rejection_record(parsed, started, transport))
        return _rejection_result(parsed)

    try:
        obj = parsed.validate()
    except WireFormatError:
        # The exception message names a field path and expected type, but the
        # rejection frame, log record, and event stay fixed so no payload
        # content can reach an observer.
        _emit_dispatch_outcome(_rejection_record(parsed, started, transport))
        return _rejection_result(parsed)

    response, error_category = _execute_request(server, parsed.processor, obj)
    correlation_id = _resolve_correlation_id(parsed, obj)
    outcome: _DispatchOutcome = "success"
    if error_category is not None:
        outcome = "handler_error"
    _emit_dispatch_outcome(
        _DispatchRecord(
            kind=parsed.kind,
            request=obj,
            outcome=outcome,
            duration_ms=_observability.elapsed_ms(started),
            error_category=error_category,
            correlation_id=correlation_id,
            transport=transport,
        )
    )
    return _RequestResult(
        response_bytes=_encode_response(response),
        correlation_id=correlation_id,
    )


def _raise_invalid_request_dispatch(
    processor: _RequestProcessor, obj: Invocation | PassthroughResult
) -> typ.NoReturn:
    """Raise when the request registry maps a validator to the wrong hook.

    Raises
    ------
    TypeError
        Always, naming the mismatched processor and payload type.
    """
    msg = f"Request processor {processor!r} does not match validated "
    msg += f"payload {type(obj).__name__}"
    raise TypeError(msg)


def _execute_request(
    server: _BaseIPCServer[typ.Any],
    processor: _RequestProcessor,
    obj: Invocation | PassthroughResult,
) -> tuple[Response, str | None]:
    """Run the processor for a validated request, turning failures into responses."""
    try:
        match processor, obj:
            case "handle_invocation", Invocation() as invocation:
                return server.handle_invocation(invocation), None
            case "handle_passthrough_result", PassthroughResult() as result:
                return server.handle_passthrough_result(result), None
            case _:
                return _raise_invalid_request_dispatch(processor, obj)
    except Exception as exc:  # ruff: ignore[blind-except] - IPC converts arbitrary application handler failures into responses.
        message = str(exc) or exc.__class__.__name__
        return Response(stderr=message, exit_code=1), exc.__class__.__name__
