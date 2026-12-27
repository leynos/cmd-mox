"""Client helpers for talking to the IPC server."""

from __future__ import annotations

import contextlib
import dataclasses as dc
import json
import os
import random
import socket
import time
import typing as typ
from functools import partial
from pathlib import Path

from cmd_mox import _path_utils as path_utils
from cmd_mox._validators import validate_positive_finite_timeout
from cmd_mox.environment import CMOX_IPC_SOCKET_ENV
from cmd_mox.ipc.windows import (
    ERROR_FILE_NOT_FOUND,
    ERROR_PIPE_BUSY,
    PIPE_CHUNK_SIZE,
    NamedPipeBackend,
    PipeReadOptions,
    derive_pipe_name,
    read_pipe_message,
)

from . import _client_events, _observability, _retry, wire
from ._limits import MAX_MESSAGE_SIZE
from ._overlapped_io import (
    OverlappedCancelled,
    PipeIoSession,
    read_overlapped_chunk,
    write_overlapped_message,
)
from ._retry import RetryConfig, _RetryStrategy
from .constants import KIND_INVOCATION, KIND_PASSTHROUGH_RESULT
from .deadline import (
    TIMEOUT_MESSAGE,
    compute_deadline,
    remaining,
    resolve_deadline,
    timeout_ms,
)
from .json_utils import parse_json_safely
from .socket_utils import ReadOptions, read_until_eof

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox.domain import Invocation, PassthroughResult, Response


def _calculate_retry_delay(attempt: int, backoff: float, jitter: float) -> float:
    """Return the retry delay drawn from this module's jitter source.

    Binding the draw here keeps the process-wide :mod:`random` module out of
    the retry policy, so tests can replace ``cmd_mox.ipc.client.random`` with a
    recorder without affecting every other user of :mod:`random`.

    Parameters
    ----------
    attempt:
        Zero-based index of the failed attempt.
    backoff:
        Base delay between attempts in seconds.
    jitter:
        Fractional randomization of the delay, from ``0.0`` to ``1.0``.

    Returns
    -------
    float
        The bounded, optionally jittered retry delay in seconds.
    """
    return _retry._calculate_retry_delay(
        attempt,
        backoff,
        jitter,
        uniform=random.uniform,  # ruff: ignore[suspicious-non-cryptographic-random-usage] - non-cryptographic jitter for retry backoff
    )


def _retry_with_backoff[T](
    func: cabc.Callable[[int], T],
    *,
    retry_config: RetryConfig,
    strategy: _RetryStrategy | None = None,
) -> T:
    """Run *func* with the backoff policy and this module's jitter source.

    Parameters
    ----------
    func:
        Callable receiving the zero-based attempt index.
    retry_config:
        Attempt limit, backoff, and jitter policy.
    strategy:
        Optional hooks observing and gating the retry sequence.

    Returns
    -------
    T
        The value returned by the first successful invocation of *func*.
    """
    return _retry._retry_with_backoff(
        func,
        retry_config=retry_config,
        strategy=strategy,
        uniform=random.uniform,  # ruff: ignore[suspicious-non-cryptographic-random-usage] - non-cryptographic jitter for retry backoff
    )


@dc.dataclass(frozen=True, slots=True)
class _ConnectionContext:
    """Transport settings and metadata shared throughout one client request."""

    timeout: float
    retry_config: RetryConfig
    correlation_id: str | None = None
    deadline: float | None = None
    socket_path: Path | None = None

    def validate(self) -> None:
        """Reject an unusable timeout before any transport work begins."""
        validate_positive_finite_timeout(self.timeout)


def _create_backend() -> NamedPipeBackend:
    """Return the Win32 backend the pipe transport runs on.

    Imported here rather than at module scope so the module stays importable
    off Windows, where :mod:`cmd_mox.ipc._win32_named_pipe_backend` binds
    ``None`` module stand-ins and the transport is never started. A test that
    fakes the platform replaces this function, exactly as it replaces the
    server's construction site.

    Returns
    -------
    NamedPipeBackend
        The real Win32 adapter over the guarded ``pywin32`` bindings.
    """
    from ._win32_named_pipe_backend import Win32NamedPipeBackend

    return Win32NamedPipeBackend()


def _log_connect_retry(
    transport: _observability.Transport,
    attempt: int,
    exc: Exception,
    context: _ConnectionContext,
) -> None:
    """Emit the bounded connect-retry event for *transport*.

    The bounded event is the only report: the endpoint and the exception
    message are both on the observability never-log list.
    """
    _client_events.emit_connect_retry(transport, attempt, exc, context.correlation_id)


def _connect_unix_with_retries(
    sock_path: Path,
    context: _ConnectionContext,
    *,
    deadline: float | None = None,
) -> socket.socket:
    """Connect to *sock_path* retrying on :class:`OSError`.

    Returns
    -------
    socket.socket
        The connected Unix domain socket.
    """
    address = str(sock_path)
    request_deadline = resolve_deadline(
        context.timeout,
        deadline=deadline,
        fallback=context.deadline,
        compute=compute_deadline,
    )
    remaining(request_deadline)

    def attempt_connect(_attempt: int) -> socket.socket:
        """Open a fresh Unix socket and connect it, closing it if connect fails."""
        remaining(request_deadline)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(remaining(request_deadline))
            sock.connect(address)
        except OSError:
            sock.close()
            raise
        return sock

    def bounded_sleep(delay: float) -> None:
        """Limit retry backoff to the remaining request deadline."""
        time.sleep(min(delay, remaining(request_deadline)))

    return _retry_with_backoff(
        attempt_connect,
        retry_config=context.retry_config,
        strategy=_RetryStrategy(
            on_failure=partial(_log_connect_retry, "unix", context=context),
            sleep=bounded_sleep,
        ),
    )


def _get_validated_socket_path() -> Path:
    """Fetch the IPC socket path from the environment.

    Returns
    -------
    Path
        The configured IPC socket path.

    Raises
    ------
    RuntimeError
        If the socket path environment variable is unset.
    """
    sock = os.environ.get(CMOX_IPC_SOCKET_ENV)
    if sock is None:
        msg = f"{CMOX_IPC_SOCKET_ENV} is not set"
        raise RuntimeError(msg)
    return Path(sock)


def _read_all(sock: socket.socket, deadline: float) -> bytes:
    """Read *sock* to EOF within the shared message-size bound.

    Returns
    -------
    bytes
        Every byte received before the peer closed the connection.
    """
    return read_until_eof(
        sock,
        deadline,
        ReadOptions(
            max_bytes=MAX_MESSAGE_SIZE,
            remaining_time=remaining,
        ),
    )


def _send_unix_request(
    sock_path: Path,
    payload: bytes,
    context: _ConnectionContext,
) -> bytes:
    """Send one payload over a retried Unix connection and return the full reply."""
    deadline = resolve_deadline(
        context.timeout, fallback=context.deadline, compute=compute_deadline
    )
    remaining(deadline)
    with _connect_unix_with_retries(sock_path, context, deadline=deadline) as client:
        client.settimeout(remaining(deadline))
        client.sendall(payload)
        client.settimeout(remaining(deadline))
        client.shutdown(socket.SHUT_WR)
        return _read_all(client, deadline)


def _decode_response(raw: bytes) -> Response:
    """Parse raw reply bytes into a Response, rejecting invalid JSON."""
    parsed = parse_json_safely(raw)
    if parsed is None:
        msg = "Invalid JSON from IPC server"
        raise RuntimeError(msg)
    return wire.decode_response(parsed)


def _should_retry_pipe_error(exc: object, attempt: int, max_retries: int) -> bool:
    """Return True when *exc* represents a retryable pipe error.

    Returns
    -------
    bool
        ``True`` when *exc* is a busy/not-found pipe error and attempts remain.
    """
    if getattr(exc, "winerror", None) not in {ERROR_PIPE_BUSY, ERROR_FILE_NOT_FOUND}:
        return False
    return attempt < max_retries - 1


def _bounded_delay(delay: float, deadline: float | None) -> float:
    """Clamp *delay* to whatever budget *deadline* leaves, if any."""
    return delay if deadline is None else min(delay, remaining(deadline))


def _wait_for_pipe_availability(
    backend: NamedPipeBackend,
    pipe_name: str,
    delay: float,
    *,
    deadline: float | None = None,
) -> None:
    """Wait for *pipe_name* to become available, falling back to sleep.

    Both the Win32 wait and the fallback sleep are limited by whatever budget
    the shared *deadline* has left, and the remaining budget is re-read after
    the wait so a slow ``WaitNamedPipe`` cannot overshoot it.

    Raises
    ------
    TimeoutError
        The shared deadline expired before the pipe became available.
    """  # ruff: ignore[extraneous-docstring-exception] - the shared budget raises it, not this helper
    wait_ms = timeout_ms(_bounded_delay(delay, deadline))
    try:
        backend.wait_named_pipe(pipe_name, wait_ms)
    except backend.error:
        # A wait that cannot be satisfied is only a hint; the retry loop has
        # the final say and the sleep below keeps it from spinning.
        time.sleep(_bounded_delay(delay, deadline))


def _connect_pipe_with_retries(
    backend: NamedPipeBackend,
    pipe_name: os.PathLike[str] | str,
    context: _ConnectionContext,
    *,
    deadline: float | None = None,
) -> object:
    """Open a handle to the named pipe, retrying while it is busy or missing.

    An omitted *deadline* falls back to the context's shared deadline and then
    to one computed from the context timeout. The chosen deadline bounds every
    attempt, so retries can never extend the caller's budget.

    Parameters
    ----------
    backend:
        The Win32 port every open and wait goes through.
    pipe_name:
        The pipe to open, as a path-like or a string.
    context:
        Transport settings for this request.
    deadline:
        Absolute budget shared with the rest of the request, when the caller
        has one.

    Returns
    -------
    object
        The opened, message-mode pipe handle.
    """
    pipe_name_str = os.fspath(pipe_name)
    connect_deadline = resolve_deadline(
        context.timeout,
        deadline=deadline,
        fallback=context.deadline,
        compute=compute_deadline,
    )
    remaining(connect_deadline)

    def open_handle(_attempt: int) -> object:
        """Open the pipe only while the shared connect budget remains."""
        remaining(connect_deadline)
        return backend.open_pipe(pipe_name_str)

    def sleep(delay: float) -> None:
        """Wait for the pipe to become available, bounded by the connect deadline."""
        _wait_for_pipe_availability(
            backend,
            pipe_name_str,
            delay,
            deadline=connect_deadline,
        )

    return _retry_with_backoff(
        open_handle,
        retry_config=context.retry_config,
        strategy=_RetryStrategy(
            on_failure=partial(_log_connect_retry, "named_pipe", context=context),
            should_retry=_should_retry_pipe_error,
            sleep=sleep,
        ),
    )


def _read_pipe_reply(
    backend: NamedPipeBackend,
    handle: object,
    deadline: float,
) -> bytes:
    """Read the reply from *handle* within *deadline*.

    Returns
    -------
    bytes
        Every byte of the server's reply.
    """
    session = PipeIoSession(backend=backend)

    def read_chunk(chunk_size: int) -> tuple[int, bytes]:
        """Read one chunk through the shared client-side overlapped helper."""
        try:
            return read_overlapped_chunk(
                session,
                handle,
                chunk_size=chunk_size,
                deadline=deadline,
            )
        except OverlappedCancelled as exc:
            raise TimeoutError(TIMEOUT_MESSAGE) from exc

    return read_pipe_message(
        read_chunk=read_chunk,
        error=backend.error,
        options=PipeReadOptions(
            chunk_size=PIPE_CHUNK_SIZE,
            max_bytes=MAX_MESSAGE_SIZE,
        ),
    )


def _send_pipe_request(
    sock_path: Path,
    payload: bytes,
    context: _ConnectionContext,
) -> bytes:
    """Send one payload over a named pipe and return the full reply.

    The pipe transport shares a single absolute deadline with the Unix
    transport: connecting, writing the request, and reading the reply all draw
    down the same budget. A caller that supplies no deadline grants the context
    timeout from now, measured after the payload was encoded.

    Both I/O phases run through the same overlapped helper the server uses, so
    an expired request is cancelled and drained on the thread that issued it
    rather than abandoned to a helper thread. The timeout is reported once that
    drain returns, so the report can trail the deadline by the time it takes the
    cancelled operation to settle; no worker is left holding the handle.

    Returns
    -------
    bytes
        Every byte of the server's reply.

    Raises
    ------
    TimeoutError
        If the shared deadline expires during the connect, the request write,
        or the reply read. Both I/O phases translate the shared helper's
        cancellation signal into this error, so the internal signal never
        escapes to a caller that only handles timeouts.
    """
    backend = _create_backend()
    pipe_name = derive_pipe_name(sock_path)
    deadline = resolve_deadline(
        context.timeout, fallback=context.deadline, compute=compute_deadline
    )
    handle = _connect_pipe_with_retries(
        backend,
        pipe_name,
        context,
        deadline=deadline,
    )
    session = PipeIoSession(backend=backend)
    try:
        try:
            write_overlapped_message(session, handle, payload, deadline=deadline)
        except OverlappedCancelled as exc:
            raise TimeoutError(TIMEOUT_MESSAGE) from exc
        return _read_pipe_reply(backend, handle, deadline)
    finally:
        # Closing is unconditional and last: the helper has already drained
        # any cancelled operation by the time its error escapes, so the handle
        # is safe to release on every path. A close that fails must not mask
        # the request error already propagating.
        with contextlib.suppress(backend.error):
            backend.close_handle(handle)


def _build_request_envelope(kind: str, data: dict[str, typ.Any]) -> tuple[bytes, str]:
    """Encode *data* as a request envelope of *kind*.

    The envelope adds two fields alongside the model's own: ``kind`` and the
    opaque ``correlation_id``. Both are stripped by the server before the body
    is validated.

    Returns
    -------
    tuple[bytes, str]
        The encoded envelope and its correlation identifier.
    """
    correlation_id = _client_events.resolve_correlation_id(data)
    payload = dict(data)
    payload["kind"] = kind
    payload["correlation_id"] = correlation_id
    return json.dumps(payload).encode("utf-8"), correlation_id


def _dispatch_request(payload: bytes, context: _ConnectionContext) -> bytes:
    """Send *payload* over the transport this host uses.

    Returns
    -------
    bytes
        The raw response bytes returned by the server.
    """
    # Validate once at the transport boundary rather than in each transport
    # helper, so a request cannot reach either retry loop unvalidated.
    context.validate()
    sock_path = context.socket_path or _get_validated_socket_path()
    if path_utils.IS_WINDOWS:
        return _send_pipe_request(sock_path, payload, context)
    return _send_unix_request(sock_path, payload, context)


def _perform_request(
    payload: bytes, kind: str, context: _ConnectionContext
) -> Response:
    """Send *payload*, emitting bounded request-lifecycle events.

    Returns
    -------
    Response
        The decoded server response.
    """
    started = time.perf_counter()
    _client_events.RequestEvent(
        kind=kind,
        outcome="started",
        correlation_id=context.correlation_id,
        message_size=len(payload),
    ).emit()
    try:
        response = _decode_response(_dispatch_request(payload, context))
    except Exception as exc:
        _client_events.RequestEvent(
            kind=kind,
            outcome="error",
            correlation_id=context.correlation_id,
            duration_ms=_observability.elapsed_ms(started),
            error_category=type(exc).__name__,
        ).emit()
        raise
    _client_events.RequestEvent(
        kind=kind,
        outcome="success",
        correlation_id=context.correlation_id,
        duration_ms=_observability.elapsed_ms(started),
    ).emit()
    return response


def _send_request(
    kind: str,
    data: dict[str, typ.Any],
    context: _ConnectionContext,
) -> Response:
    """Send a JSON request of *kind* to the IPC server.

    Returns
    -------
    Response
    """
    payload_bytes, correlation_id = _build_request_envelope(kind, data)
    context = dc.replace(context, correlation_id=correlation_id)
    return _perform_request(payload_bytes, kind, context)


def invoke_server(  # ruff: ignore[too-many-parameters] - existing public deadline and retry arguments remain compatible with an explicit endpoint
    invocation: Invocation,
    timeout: float,
    retry_config: RetryConfig | None = None,
    *,
    deadline: float | None = None,
    socket_path: Path | None = None,
) -> Response:
    """Send *invocation* to the IPC server and return its response.

    Both transports share one absolute deadline across connecting, writing the
    request, and reading the reply, so retries and connection attempts cannot
    extend the caller's budget. On Windows an expired request cancels and
    drains its overlapped I/O on the calling thread. The drain polls for a
    short grace, so a cooperative cancellation reports the timeout promptly; a
    driver that ignores the cancellation can delay the report until the
    operation settles, because the buffer must outlive it.

    Parameters
    ----------
    invocation : Invocation
        Request to send.
    timeout : float
        Request limit in seconds, used when *deadline* is omitted.
    retry_config : RetryConfig or None, optional
        Connection retry policy.
    deadline : float or None, optional
        Absolute monotonic deadline shared with preceding shim work, such as
        capturing stdin. ``None`` grants *timeout* from now.

    socket_path : pathlib.Path or None, optional
        Endpoint already parsed by the shim. Other callers may omit it.

    Returns
    -------
    Response
        The IPC server's response to the invocation.
    """
    return _send_request(
        KIND_INVOCATION,
        wire.invocation_to_payload(invocation),
        _ConnectionContext(
            timeout,
            retry_config or RetryConfig(),
            deadline=deadline,
            socket_path=socket_path,
        ),
    )


def report_passthrough_result(  # ruff: ignore[too-many-parameters] - existing public deadline and retry arguments remain compatible with an explicit endpoint
    result: PassthroughResult,
    timeout: float,
    retry_config: RetryConfig | None = None,
    *,
    deadline: float | None = None,
    socket_path: Path | None = None,
) -> Response:
    """Send passthrough execution results back to the IPC server.

    Both transports share one absolute deadline across connecting, writing the
    report, and reading the acknowledgement. On Windows an expired report
    cancels and drains its overlapped I/O on the calling thread. The drain
    polls for a short grace, so a cooperative cancellation reports the timeout
    promptly; a driver that ignores the cancellation can delay the report until
    the operation settles, because the buffer must outlive it.

    Parameters
    ----------
    result : PassthroughResult
        Command result to report.
    timeout : float
        Request limit in seconds, used when *deadline* is omitted.
    retry_config : RetryConfig or None, optional
        Connection retry policy.
    deadline : float or None, optional
        Absolute monotonic deadline shared with the passthrough command and
        the preceding request. ``None`` grants *timeout* from now.

    socket_path : pathlib.Path or None, optional
        Endpoint already parsed by the shim. Other callers may omit it.

    Returns
    -------
    Response
        The IPC server's acknowledgement of the passthrough result.
    """
    return _send_request(
        KIND_PASSTHROUGH_RESULT,
        wire.passthrough_to_payload(result),
        _ConnectionContext(
            timeout,
            retry_config or RetryConfig(),
            deadline=deadline,
            socket_path=socket_path,
        ),
    )


__all__ = ["RetryConfig", "invoke_server", "report_passthrough_result"]
