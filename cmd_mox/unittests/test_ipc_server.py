"""Unit tests for the IPC server component."""

import contextlib
import errno
import logging
import os
import socket
import socketserver
import threading
import time
import typing as typ
from pathlib import Path
from types import SimpleNamespace

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    EnvironmentManager,
)
from cmd_mox.ipc import (
    Invocation,
    IPCHandlers,
    IPCServer,
    Response,
    RetryConfig,
    _observability,
    _server_core,
    _unix_server_base,
    invoke_server,
)
from cmd_mox.ipc import client as ipc_client_module
from cmd_mox.ipc import server as _ipc_server
from cmd_mox.ipc._retry import _DEFAULT_CONNECT_JITTER

pytestmark = pytest.mark.requires_unix_sockets

#: Left on the stub server class to reveal any assignment to ``server.timeout``.
_UNASSIGNED_TIMEOUT: typ.Final[object] = object()


def test_ipc_server_start_stop(tmp_path: Path) -> None:
    """Server creates and removes the socket path."""
    socket_path = tmp_path / "ipc.sock"
    server = IPCServer(socket_path)
    server.start()
    assert socket_path.exists()
    server.stop()
    assert not socket_path.exists()


def test_ipc_server_restart(tmp_path: Path) -> None:
    """Server instance can be started again after stopping."""
    socket_path = tmp_path / "ipc.sock"
    server = IPCServer(socket_path)
    server.start()
    server.stop()
    server.start()
    assert socket_path.exists()
    server.stop()


def test_ipc_server_passes_accept_timeout_as_the_serve_poll_interval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unix_server_base_cache: None,
    stub_unix_stream_server: type[socketserver.BaseServer],
) -> None:
    """The accept timeout is the serving loop's poll interval."""
    recorded: list[float] = []

    def record_poll_interval(
        _self: socketserver.BaseServer, poll_interval: float = 0.5
    ) -> None:
        """Record the poll interval the accept loop was started with."""
        recorded.append(poll_interval)

    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)
    monkeypatch.setattr(
        socketserver,
        "ThreadingUnixStreamServer",
        stub_unix_stream_server,
        raising=False,
    )
    monkeypatch.setattr(stub_unix_stream_server, "serve_forever", record_poll_interval)
    # ``BaseServer.timeout`` is a class attribute, so a sentinel left in place
    # proves the backend no longer assigns it: the old code set it to the
    # accept timeout, which never reached the loop's ``select`` call.
    monkeypatch.setattr(stub_unix_stream_server, "timeout", _UNASSIGNED_TIMEOUT)

    server = IPCServer(tmp_path / "unused.sock", timeout=5.0, accept_timeout=0.25)
    backend, thread = server._create_backend()
    thread.start()
    thread.join(1.0)

    assert recorded == [0.25], "the accept timeout did not reach serve_forever"
    assert backend.timeout is _UNASSIGNED_TIMEOUT, (
        "the backend still assigned server.timeout"
    )


def test_ipc_server_rejects_an_accept_timeout_no_selector_can_represent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrepresentable poll interval is refused before a backend exists.

    ``serve_forever`` converts the interval to a millisecond timeout held in a
    C ``int``, so an oversized value raises ``OverflowError`` inside the
    serving thread, which would leave the server unable to accept at all.
    """
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)

    with pytest.raises(ValueError, match="accept_timeout must not exceed"):
        IPCServer(
            tmp_path / "unused.sock",
            timeout=5.0,
            accept_timeout=_server_core.MAX_ACCEPT_TIMEOUT * 2,
        )


def test_ipc_server_stop_is_bounded_by_the_accept_poll_interval(
    tmp_path: Path,
) -> None:
    """An idle server notices shutdown within one accept poll."""
    server = IPCServer(tmp_path / "ipc.sock", timeout=5.0, accept_timeout=0.05)
    server.start()

    started = time.monotonic()
    server.stop()
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, "stop() waited for more than one accept poll interval"


def test_ipc_server_exports_environment() -> None:
    """Starting IPCServer under EnvironmentManager publishes env vars."""
    original_socket = os.environ.get(CMOX_IPC_SOCKET_ENV)
    original_timeout = os.environ.get(CMOX_IPC_TIMEOUT_ENV)

    with EnvironmentManager() as env:
        assert env.socket_path is not None
        with IPCServer(env.socket_path, timeout=1.25):
            assert os.environ[CMOX_IPC_SOCKET_ENV] == str(env.socket_path)
            assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "1.25"

    assert os.environ.get(CMOX_IPC_SOCKET_ENV) == original_socket
    assert os.environ.get(CMOX_IPC_TIMEOUT_ENV) == original_timeout


def test_ipc_server_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Server echoes command name via IPC."""
    socket_path = tmp_path / "ipc.sock"
    with IPCServer(socket_path):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="ls", args=["-l"], stdin="", env={})
        response = invoke_server(invocation, timeout=2.0)
        assert response.stdout == "ls"


def test_ipc_server_resolves_unix_base_on_first_backend_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unix_server_base_cache: None,
) -> None:
    """Resolve the Unix base lazily and preserve the public IPC roundtrip."""
    original_resolver = _unix_server_base._resolve_unix_server_base
    resolver_calls = 0

    def count_resolution() -> type[socketserver.BaseServer]:
        """Count each base resolution before delegating to the original resolver."""
        nonlocal resolver_calls
        resolver_calls += 1
        return original_resolver()

    monkeypatch.setattr(
        _unix_server_base,
        "_resolve_unix_server_base",
        count_resolution,
    )
    socket_path = tmp_path / "ipc-lazy.sock"
    server = IPCServer(socket_path)
    assert resolver_calls == 0, "Creating IPCServer must not resolve its base."

    with server:
        assert resolver_calls == 1, "Backend start must resolve its base once."
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        response = invoke_server(
            Invocation(command="ls", args=["-l"], stdin="", env={}),
            timeout=2.0,
        )
        assert response.stdout == "ls", "Server must echo the command name"

    assert resolver_calls == 1, "The successful base resolution must be cached."


def test_ipc_server_start_fails_if_in_use(tmp_path: Path) -> None:
    """Starting a second server on the same socket raises RuntimeError."""
    socket_path = tmp_path / "ipc.sock"
    with IPCServer(socket_path):
        other = IPCServer(socket_path)
        with pytest.raises(RuntimeError, match="in use"):
            other.start()


@pytest.mark.parametrize(
    ("jitter", "_description"),
    [
        (None, "default jitter"),
        (0.5, "custom jitter=0.5"),
    ],
)
def test_invoke_server_retries_connection_parametrized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    jitter: float | None,
    _description: str,
) -> None:
    """Client retries until the server becomes available."""
    socket_path = tmp_path / "ipc.sock"

    server = IPCServer(socket_path)
    emit_connect_retry = ipc_client_module._client_events.emit_connect_retry
    server_started = False

    def start_server_after_first_failure(
        transport: _observability.Transport,
        attempt: int,
        exception: Exception,
        correlation_id: str | None,
    ) -> None:
        """Forward each retry event and start the server after the first failure."""
        nonlocal server_started
        emit_connect_retry(transport, attempt, exception, correlation_id)
        if not server_started:
            server_started = True
            server.start()

    monkeypatch.setattr(
        ipc_client_module._client_events,
        "emit_connect_retry",
        start_server_after_first_failure,
    )
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    invocation = Invocation(command="ls", args=[], stdin="", env={})
    try:
        # Leave room for the delayed server thread to be scheduled under xdist.
        if jitter is None:
            retry_config = RetryConfig(attempts=20, backoff=0.01)
        else:
            retry_config = RetryConfig(attempts=20, backoff=0.01, jitter=jitter)
        response = invoke_server(invocation, timeout=1.0, retry_config=retry_config)
        assert response.stdout == "ls"
    finally:
        server.stop()


def test_invoke_server_exhausts_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Client gives up after exceeding the retry limit."""
    socket_path = tmp_path / "ipc.sock"
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    invocation = Invocation(command="ls", args=[], stdin="", env={})
    with pytest.raises(FileNotFoundError):
        invoke_server(
            invocation,
            timeout=0.1,
            retry_config=RetryConfig(attempts=1, backoff=0.01),
        )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"attempts": 0}, "attempts must"),
        ({"timeout": 0.0}, "timeout must"),
        ({"timeout": float("inf")}, "timeout must"),
        ({"backoff": -0.1}, "backoff must"),
        ({"backoff": float("nan")}, "backoff must"),
        ({"jitter": -0.1}, "jitter must"),
        ({"jitter": 1.1}, "jitter must"),
        ({"jitter": float("nan")}, "jitter must"),
    ],
)
def test_invoke_server_validates_params(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, typ.Any],
    match: str,
) -> None:
    """Client rejects invalid retry configuration."""
    socket_path = tmp_path / "ipc.sock"
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    invocation = Invocation(command="ls", args=[], stdin="", env={})
    timeout = kwargs.get("timeout", 1.0)
    attempts = kwargs.get("attempts", 1)
    backoff = kwargs.get("backoff", 0.0)
    jitter = kwargs.get("jitter", _DEFAULT_CONNECT_JITTER)
    with pytest.raises(ValueError, match=match):
        invoke_server(
            invocation,
            timeout=timeout,
            retry_config=RetryConfig(
                attempts=attempts,
                backoff=backoff,
                jitter=jitter,
            ),
        )


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(b"not-json", id="malformed-json"),
        pytest.param(
            b'{"stdout": "", "passthrough": {"invocation_id": "a"}, '
            b'"passthrough": null}',
            id="duplicate-key",
        ),
        pytest.param(b'{"exit_code": ' + b"9" * 5_000 + b"}", id="oversized-integer"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="excessive-nesting"),
    ],
)
def test_invoke_server_invalid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: bytes
) -> None:
    """Client raises RuntimeError on malformed or unbounded JSON from server."""
    socket_path = tmp_path / "ipc.sock"
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(socket_path))
    srv_sock.listen(1)

    def serve() -> None:
        """Accept one client, reply with malformed JSON, then close the sockets."""
        conn, _ = srv_sock.accept()
        conn.recv(1024)
        conn.sendall(reply)
        conn.close()
        srv_sock.close()

    thread = threading.Thread(target=serve)
    thread.start()
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    invocation = Invocation(command="ls", args=[], stdin="", env={})
    with pytest.raises(RuntimeError, match="Invalid JSON"):
        invoke_server(invocation, timeout=1.0)
    thread.join()


_DISCONNECT_MESSAGE = "IPC client disconnected before reply was written"


class _DisconnectObserver(logging.Handler):
    """Signal when the reply-write failure is logged."""

    def __init__(self, disconnect_logged: threading.Event) -> None:
        """Store the event to set when the disconnect is logged."""
        super().__init__()
        self._disconnect_logged = disconnect_logged

    def emit(self, record: logging.LogRecord) -> None:
        """Set the event when the server logs the reply-write disconnect at DEBUG."""
        if record.name != "cmd_mox.ipc.server" or record.levelno != logging.DEBUG:
            return
        if record.getMessage() == _DISCONNECT_MESSAGE:
            self._disconnect_logged.set()


def _assert_disconnect_is_quiet(caplog: pytest.LogCaptureFixture) -> None:
    """Assert a reply-write disconnect is logged only at DEBUG."""
    assert any(
        record.getMessage() == _DISCONNECT_MESSAGE and record.levelno == logging.DEBUG
        for record in caplog.records
    ), "The disconnect was not logged at DEBUG"
    server_records = [
        record for record in caplog.records if record.name == "cmd_mox.ipc.server"
    ]
    assert not any(record.levelno >= logging.ERROR for record in server_records), (
        "The client disconnect emitted an ERROR record"
    )
    assert not any(record.exc_info is not None for record in server_records), (
        "The client disconnect emitted an exception record"
    )


class _FailingReplyWriter:
    """Raise an I/O error at the selected reply-write stage."""

    def __init__(
        self,
        failure_point: typ.Literal["write", "flush"],
        error: OSError,
    ) -> None:
        """Store the stage to fail at and the OSError to raise there."""
        self.failure_point = failure_point
        self.error = error
        self.write_called = False
        self.flush_called = False

    def write(self, response_bytes: bytes) -> int:
        """Record the write call, raising the error if writes are set to fail."""
        self.write_called = True
        if self.failure_point == "write":
            raise self.error
        return len(response_bytes)

    def flush(self) -> None:
        """Record the flush call, raising the error if flushes are set to fail."""
        self.flush_called = True
        if self.failure_point == "flush":
            raise self.error


@pytest.mark.parametrize("failure_point", ["write", "flush"])
def test_handler_logs_reply_write_oserror_at_debug(
    failure_point: typ.Literal["write", "flush"],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write and flush errors return quietly from the request handler."""
    caplog.set_level("DEBUG", logger="cmd_mox.ipc.server")
    caplog.clear()
    writer = _FailingReplyWriter(
        failure_point, BrokenPipeError(errno.EPIPE, "Broken pipe")
    )

    def response_pipeline(
        _server: object, _raw: bytes, _transport: str
    ) -> SimpleNamespace:
        """Return a canned reply so the handler reaches the reply write."""
        return SimpleNamespace(response_bytes=b"response", correlation_id=None)

    monkeypatch.setattr(_ipc_server, "_request_pipeline", response_pipeline)
    handler = SimpleNamespace(
        request=SimpleNamespace(settimeout=lambda _timeout: None),
        _read_request_payload=lambda: b"request",
        _connection_deadline=time.monotonic() + 1.0,
        _clock=time.monotonic,
        wfile=writer,
        server=SimpleNamespace(outer=SimpleNamespace(timeout=1.0)),
    )

    _ipc_server._IPCHandler.handle(typ.cast("_ipc_server._IPCHandler", handler))

    assert writer.write_called, "The reply was not written"
    assert writer.flush_called is (failure_point == "flush"), (
        "Flush was called only when the write succeeded"
    )
    _assert_disconnect_is_quiet(caplog)


def test_handler_reports_non_disconnect_reply_write_oserror(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected reply-write errors stay visible without exception details."""
    caplog.set_level("DEBUG", logger="cmd_mox.ipc.server")
    caplog.clear()
    writer = _FailingReplyWriter("write", OSError(errno.EBADF, "Bad file descriptor"))

    def response_pipeline(
        _server: object, _raw: bytes, _transport: str
    ) -> SimpleNamespace:
        """Return a canned reply so the handler reaches the reply write."""
        return SimpleNamespace(response_bytes=b"response", correlation_id=None)

    monkeypatch.setattr(_ipc_server, "_request_pipeline", response_pipeline)
    handler = SimpleNamespace(
        request=SimpleNamespace(settimeout=lambda _timeout: None),
        _read_request_payload=lambda: b"request",
        _connection_deadline=time.monotonic() + 1.0,
        _clock=time.monotonic,
        wfile=writer,
        server=SimpleNamespace(outer=SimpleNamespace(timeout=1.0)),
    )

    _ipc_server._IPCHandler.handle(typ.cast("_ipc_server._IPCHandler", handler))

    server_records = [
        record for record in caplog.records if record.name == "cmd_mox.ipc.server"
    ]
    error_records = [
        record for record in server_records if record.levelno == logging.ERROR
    ]
    assert len(error_records) == 1, "The unexpected write failure was not reported"
    assert error_records[0].getMessage() == "IPC reply write failed", (
        "The unexpected write error did not use its bounded category"
    )
    assert error_records[0].exc_info is None, "The error exposed exception details"
    assert "Bad file descriptor" not in caplog.text, (
        "The exception message was included in the log"
    )
    assert "Traceback" not in caplog.text, "The unexpected error emitted a traceback"


def test_server_logs_client_disconnect_during_reply_write(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client closing before the reply should not produce an error log."""
    disconnect_logged = threading.Event()
    handler_started = threading.Event()
    reply_allowed = threading.Event()

    def slow_handler(_invocation: Invocation) -> Response:
        """Signal that handling started, wait for release, then return a reply."""
        handler_started.set()
        reply_allowed.wait(timeout=3.0)
        return Response(stdout="complete")

    observer = _DisconnectObserver(disconnect_logged)
    # Follow pytest's root capture handler so the event cannot race capture.
    root_logger = logging.getLogger()
    socket_path = tmp_path / "ipc.sock"

    with contextlib.ExitStack() as stack:
        root_logger.addHandler(observer)
        stack.callback(root_logger.removeHandler, observer)
        caplog.set_level("DEBUG", logger="cmd_mox.ipc.server")
        with IPCServer(
            socket_path, handlers=IPCHandlers(handler=slow_handler)
        ) as server:
            backend = server._server
            assert backend is not None, "The IPC server did not start"
            request_finished = threading.Event()
            shutdown_request = backend.shutdown_request

            def observe_request_shutdown(request: socket.socket) -> None:
                """Shut the request down, then signal that its cleanup finished."""
                shutdown_request(request)
                request_finished.set()

            monkeypatch.setattr(backend, "shutdown_request", observe_request_shutdown)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(socket_path))
                client.sendall(b'{"command":"ls","args":[],"stdin":"","env":{}}')
                client.shutdown(socket.SHUT_WR)
                assert handler_started.wait(timeout=3.0), (
                    "The server did not start handling the request"
                )

            reply_allowed.set()

            assert disconnect_logged.wait(timeout=3.0), (
                "The reply write did not report the disconnected client"
            )
            assert request_finished.wait(timeout=3.0), (
                "The request thread did not finish its socket cleanup"
            )

    _assert_disconnect_is_quiet(caplog)
    captured = capfd.readouterr()
    assert "Traceback" not in captured.err, "The server printed a traceback to stderr"
    assert "BrokenPipeError" not in captured.err, (
        "The server printed a BrokenPipeError to stderr"
    )
