"""Tests covering :class:`cmd_mox.ipc.IPCServer` callback behaviour."""

from __future__ import annotations

import json
import threading
import typing as typ

import pytest

from cmd_mox.environment import CMOX_IPC_SOCKET_ENV
from cmd_mox.ipc import (
    CallbackIPCServer,
    Invocation,
    IPCHandlers,
    IPCServer,
    PassthroughResult,
    Response,
    _server_core,
    invoke_server,
    report_passthrough_result,
)
from cmd_mox.ipc._server_core import MAX_ACCEPT_TIMEOUT

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socketserver
    from pathlib import Path

    from syrupy.assertion import SnapshotAssertion

type _RequestPayload = dict[
    str, str | int | float | bool | list[str] | dict[str, str] | None
]

pytestmark = [pytest.mark.requires_unix_sockets]


class _OverridingIPCServer(IPCServer):
    """IPC server whose hook overrides prove request dispatch remains virtual."""

    def handle_invocation(self, invocation: Invocation) -> Response:
        """Return a response that identifies the overridden invocation hook.

        Returns
        -------
        Response
            A response whose stdout names the overridden invocation's command.
        """
        return Response(stdout=f"override:{invocation.command}")

    def handle_passthrough_result(self, result: PassthroughResult) -> Response:
        """Return a response that identifies the overridden passthrough hook.

        Returns
        -------
        Response
            A response whose stdout names the overridden passthrough's invocation id.
        """
        return Response(stdout=f"override:{result.invocation_id}")


@pytest.fixture
def echo_handler() -> cabc.Callable[[Invocation], Response]:
    """Return a handler that echoes the command name.

    Returns
    -------
    cabc.Callable[[Invocation], Response]
        A handler returning the invoked command name as stdout.
    """

    def handler(invocation: Invocation) -> Response:
        """Return the invoked command name as stdout."""
        return Response(stdout=invocation.command)

    return handler


@pytest.fixture
def passthrough_handler() -> cabc.Callable[[PassthroughResult], Response]:
    """Return a handler that returns a fixed passthrough response.

    Returns
    -------
    cabc.Callable[[PassthroughResult], Response]
        A handler returning a fixed "passthrough" response.
    """

    def handler(_result: PassthroughResult) -> Response:
        """Return a fixed passthrough response."""
        return Response(stdout="passthrough")

    return handler


@pytest.mark.usefixtures("tmp_path")
def test_ipcserver_default_invocation_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IPCServer should retain the legacy echo behaviour without a handler."""
    socket_path = tmp_path / "ipc.sock"

    with IPCServer(socket_path):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="cmd", args=["--flag"], stdin="", env={})
        response = invoke_server(invocation, timeout=1.0)

    assert response.stdout == "cmd", "response.stdout should equal 'cmd'"
    assert isinstance(response.stderr, str), "stderr must be a string"
    assert not response.stderr, "Unexpected response.stderr"
    assert response.exit_code == 0, "response.exit_code should equal 0"


@pytest.mark.usefixtures("tmp_path")
def test_ipcserver_invocation_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IPCServer should delegate invocations to the configured handler."""
    socket_path = tmp_path / "ipc.sock"
    seen: list[Invocation] = []

    def handler(invocation: Invocation) -> Response:
        """Record invocations and return a distinctive response.

        Returns
        -------
        Response
            A fixed response identifying this handler as having run.
        """
        seen.append(invocation)
        return Response(stdout="handled", stderr="err", exit_code=2)

    with IPCServer(socket_path, handlers=IPCHandlers(handler=handler)):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="cmd", args=["--flag"], stdin="", env={})
        response = invoke_server(invocation, timeout=1.0)

    assert seen, "Expected seen"
    assert seen[0].command == "cmd", "seen[0].command should equal 'cmd'"
    assert response.stdout == "handled", "response.stdout should equal 'handled'"
    assert response.stderr == "err", "response.stderr should equal 'err'"
    assert response.exit_code == 2, "response.exit_code should equal 2"


@pytest.mark.usefixtures("tmp_path")
def test_ipcserver_handler_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IPCServer should surface handler exceptions via error responses."""
    socket_path = tmp_path / "ipc.sock"

    def handler(_invocation: Invocation) -> Response:
        """Raise a RuntimeError to exercise the error response path."""
        msg = "handler failed"
        raise RuntimeError(msg)

    with IPCServer(socket_path, handlers=IPCHandlers(handler=handler)):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="cmd", args=[], stdin="", env={})
        response = invoke_server(invocation, timeout=1.0)

    assert response.exit_code == 1, "response.exit_code should equal 1"
    assert "handler failed" in response.stderr, (
        "'handler failed' should be in response.stderr"
    )
    assert isinstance(response.stdout, str), "stdout must be a string"
    assert not response.stdout, "Unexpected response.stdout"


@pytest.mark.usefixtures("tmp_path")
def test_ipcserver_default_passthrough_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passthroughs should raise when no handler is configured."""
    socket_path = tmp_path / "ipc.sock"

    with IPCServer(socket_path):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        result = PassthroughResult(
            invocation_id="123",
            stdout="out",
            stderr="err",
            exit_code=0,
        )
        response = report_passthrough_result(result, timeout=1.0)

    assert response.exit_code == 1, "response.exit_code should equal 1"
    assert "Unhandled passthrough result for 123" in response.stderr, (
        "'Unhandled passthrough result for 123' should be in response.stderr"
    )
    assert isinstance(response.stdout, str), "stdout must be a string"
    assert not response.stdout, "Unexpected response.stdout"


@pytest.mark.usefixtures("tmp_path")
def test_ipcserver_passthrough_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    echo_handler: cabc.Callable[[Invocation], Response],
) -> None:
    """IPCServer should delegate passthrough results when a handler is provided."""
    socket_path = tmp_path / "ipc.sock"
    seen: list[PassthroughResult] = []

    def passthrough_handler(result: PassthroughResult) -> Response:
        """Capture passthrough results and return a custom response.

        Returns
        -------
        Response
            A fixed response identifying this passthrough handler as having run.
        """
        seen.append(result)
        return Response(stdout="passthrough", exit_code=5)

    with IPCServer(
        socket_path,
        handlers=IPCHandlers(
            handler=echo_handler,
            passthrough_handler=passthrough_handler,
        ),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        result = PassthroughResult(
            invocation_id="123",
            stdout="out",
            stderr="err",
            exit_code=0,
        )
        response = report_passthrough_result(result, timeout=1.0)

    assert seen, "Expected seen"
    assert seen[0].invocation_id == "123", "seen[0].invocation_id should equal '123'"
    assert response.stdout == "passthrough", (
        "response.stdout should equal 'passthrough'"
    )
    assert response.exit_code == 5, "response.exit_code should equal 5"


def test_handle_invocation_default(tmp_path: Path) -> None:
    """Direct invocation handling should echo when no handler is set."""
    server = IPCServer(tmp_path / "ipc.sock")
    invocation = Invocation(command="cmd", args=["--flag"], stdin="", env={})

    response = server.handle_invocation(invocation)

    assert response.stdout == "cmd", "response.stdout should equal 'cmd'"
    assert isinstance(response.stderr, str), "stderr must be a string"
    assert not response.stderr, "Unexpected response.stderr"
    assert response.exit_code == 0, "response.exit_code should equal 0"


def test_handle_invocation_custom_handler(tmp_path: Path) -> None:
    """Direct invocation handling should delegate to the configured handler."""
    seen: list[Invocation] = []

    def handler(invocation: Invocation) -> Response:
        """Record the invocation and return a custom response."""
        seen.append(invocation)
        return Response(stdout="handled", stderr="err", exit_code=3)

    server = IPCServer(
        tmp_path / "ipc.sock",
        handlers=IPCHandlers(handler=handler),
    )
    invocation = Invocation(command="cmd", args=["--flag"], stdin="", env={})

    response = server.handle_invocation(invocation)

    assert [item.command for item in seen] == ["cmd"], (
        "[item.command for item in seen] should equal ['cmd']"
    )
    assert response.stdout == "handled", "response.stdout should equal 'handled'"
    assert response.stderr == "err", "response.stderr should equal 'err'"
    assert response.exit_code == 3, "response.exit_code should equal 3"


def test_parse_payload_handles_invalid_utf8(caplog: pytest.LogCaptureFixture) -> None:
    """Invalid UTF-8 payloads should log and return ``None`` instead of raising."""
    caplog.set_level("ERROR", logger="cmd_mox.ipc._server_core")

    result = _server_core._parse_payload(b"\xff\xfe")

    assert result is None, "result should be None"
    assert "malformed JSON" in caplog.text, "'malformed JSON' should be in caplog.text"


@pytest.mark.parametrize(
    (
        "kind",
        "payload",
        "expected_validator",
        "expected_processor",
    ),
    [
        (
            _server_core.KIND_PASSTHROUGH_RESULT,
            {
                "invocation_id": "abc",
                "stdout": "out",
                "stderr": "err",
                "exit_code": 2,
            },
            _server_core.decode_passthrough_result,
            "handle_passthrough_result",
        ),
        (
            _server_core.KIND_INVOCATION,
            {
                "command": "ls",
                "args": [],
                "stdin": "",
                "env": {},
            },
            _server_core.decode_invocation,
            "handle_invocation",
        ),
    ],
)
def test_parse_payload_returns_handler_metadata(
    kind: str,
    payload: _RequestPayload,
    expected_validator: _server_core._RequestValidator,
    expected_processor: str,
) -> None:
    """Parsed requests should carry handler metadata for pipeline steps.

    The processor identifies the public server hook selected after validation.
    """
    raw = json.dumps({"kind": kind, **payload}).encode()

    parsed = _server_core._parse_payload(raw)

    assert parsed is not None, "parsed should not be None"
    assert parsed.kind == kind, "parsed.kind should equal kind"
    assert parsed.validator is expected_validator, (
        "parsed.validator should be expected_validator"
    )
    assert parsed.processor is expected_processor, (
        "parsed.processor should be expected_processor"
    )
    assert parsed.payload == payload, "parsed.payload should equal payload"


def test_request_pipeline_validates_and_dispatches(tmp_path: Path) -> None:
    """The request pipeline should validate, dispatch, and encode responses."""
    handled: list[str] = []

    def handler(invocation: Invocation) -> Response:
        """Record the dispatched command and return a fixed response."""
        handled.append(invocation.command)
        return Response(stdout="ok", stderr="", exit_code=0)

    ipc_server = IPCServer(
        tmp_path / "ipc.sock",
        handlers=IPCHandlers(handler=handler),
    )

    raw = json.dumps({
        "kind": _server_core.KIND_INVOCATION,
        "command": "echo",
        "args": [],
        "stdin": "",
        "env": {},
    }).encode()

    result = _server_core._request_pipeline(ipc_server, raw)

    response_bytes = result.response_bytes
    assert response_bytes is not None, "response_bytes should not be None"
    assert handled == ["echo"], "handled should equal ['echo']"
    payload = json.loads(response_bytes.decode("utf-8"))
    assert payload == {"stdout": "ok", "stderr": "", "exit_code": 0, "env": {}}, (
        "payload should equal {'stdout': 'ok', 'stderr': '', 'exit_code': 0, 'env': {}}"
    )


@pytest.mark.parametrize(
    ("payload", "expected_stdout"),
    [
        (
            {
                "kind": _server_core.KIND_INVOCATION,
                "command": "echo",
                "args": [],
                "stdin": "",
                "env": {},
            },
            "override:echo",
        ),
        (
            {
                "kind": _server_core.KIND_PASSTHROUGH_RESULT,
                "invocation_id": "abc",
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
            },
            "override:abc",
        ),
    ],
)
def test_request_pipeline_dispatches_to_overridden_handlers(
    tmp_path: Path,
    payload: _RequestPayload,
    expected_stdout: str,
) -> None:
    """Network request dispatch should honour overridden public handler hooks."""
    ipc_server = _OverridingIPCServer(tmp_path / "ipc.sock")

    result = _server_core._request_pipeline(ipc_server, json.dumps(payload).encode())

    response_bytes = result.response_bytes
    assert response_bytes is not None, "Request pipeline did not return a response"
    response = json.loads(response_bytes.decode("utf-8"))
    assert response["stdout"] == expected_stdout, "Override was bypassed by dispatch"


def test_socket_dispatches_to_overridden_invocation_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Socket requests should invoke an IPCServer invocation override."""
    socket_path = tmp_path / "ipc.sock"

    with _OverridingIPCServer(socket_path):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        response = invoke_server(
            Invocation(command="git", args=["status"], stdin="", env={}),
            timeout=1.0,
        )

    assert response.stdout == "override:git", "Invocation override was bypassed"


def test_socket_dispatches_to_overridden_passthrough_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Socket requests should invoke an IPCServer passthrough override."""
    socket_path = tmp_path / "ipc.sock"

    with _OverridingIPCServer(socket_path):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        response = report_passthrough_result(
            PassthroughResult(
                invocation_id="passthrough-123",
                stdout="",
                stderr="",
                exit_code=0,
            ),
            timeout=1.0,
        )

    assert response.stdout == "override:passthrough-123", (
        "Passthrough override was bypassed"
    )


def test_request_pipeline_validation_failure_returns_error_frame(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Validation failures should return a safe error frame without dispatch."""
    calls: list[Invocation] = []

    def failing_validator(_payload: object) -> Invocation:
        """Reject the payload so dispatch must be skipped.

        Raises
        ------
        WireFormatError
            Always, to exercise the invalid-request path.
        """
        msg = "payload rejected"
        raise _server_core.WireFormatError(msg)

    def spy_processor(
        _server: IPCServer, invocation: Invocation
    ) -> Response:  # pragma: no cover - guarded by validation
        """Record any unexpected dispatch after validation failure.

        Returns
        -------
        Response
            A placeholder response if validation unexpectedly dispatches.
        """
        calls.append(invocation)
        return Response(stdout="ok")

    monkeypatch.setitem(
        _server_core._REQUEST_HANDLERS,
        _server_core.KIND_INVOCATION,
        (failing_validator, spy_processor),
    )

    ipc_server = IPCServer(tmp_path / "ipc.sock")
    raw = json.dumps({
        "kind": _server_core.KIND_INVOCATION,
        "command": "echo",
        "args": [],
        "stdin": "",
        "env": {},
    }).encode()

    result = _server_core._request_pipeline(ipc_server, raw)

    response_bytes = result.response_bytes
    assert response_bytes is not None, "Validation failure should return an error frame"
    payload = json.loads(response_bytes.decode("utf-8"))
    assert payload["exit_code"] == 1, "Validation failures must be non-zero"
    assert payload["stderr"] == "IPC request payload failed validation\n", (
        "Validation errors should be described without request contents"
    )
    assert not calls, "Validation failure should prevent processor dispatch"


def test_decode_payload_rejects_non_mapping(caplog: pytest.LogCaptureFixture) -> None:
    """Non-object JSON should be rejected with a clear log entry."""
    caplog.set_level("ERROR", logger="cmd_mox.ipc._server_core")

    result = _server_core._decode_payload(json.dumps([1, 2, 3]).encode())

    assert result is None, "Non-object JSON unexpectedly produced a payload mapping"
    assert "IPC payload is not a mapping" in caplog.text, (
        "Non-mapping JSON was not logged without including its payload contents"
    )


def test_encode_response_serialises_response_fields(
    snapshot: SnapshotAssertion,
) -> None:
    """Response encoding should produce JSON bytes matching the model."""
    response = Response(stdout="out", stderr="err", exit_code=5, env={"KEY": "VAL"})

    encoded = _server_core._encode_response(response)
    payload = json.loads(encoded.decode("utf-8"))

    assert payload == snapshot, "Encoded IPC response payload changed"


def test_request_pipeline_rejects_unknown_kind(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Unknown IPC kinds should return a bounded error frame."""
    caplog.set_level("ERROR", logger="cmd_mox.ipc._server_core")
    ipc_server = IPCServer(tmp_path / "ipc.sock")

    result = _server_core._request_pipeline(
        ipc_server,
        json.dumps({"kind": "mystery", "correlation_id": "unparsed-123"}).encode(),
    )

    response_bytes = result.response_bytes
    assert response_bytes is not None, "Unknown kind did not return an error frame"
    assert result.correlation_id is None, "Unknown kind must not retain an unparsed ID"
    response = json.loads(response_bytes.decode("utf-8"))
    assert response["exit_code"] == 1, "Unknown request kind must fail"
    assert "could not be parsed" in response["stderr"], (
        "Unknown request kind did not receive a diagnostic"
    )
    assert "Unknown IPC payload kind" in caplog.text, (
        "'Unknown IPC payload kind' should be in caplog.text"
    )


def test_request_pipeline_rejects_malformed_json_without_leaking_payload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Malformed requests receive a safe response frame and bounded log."""
    caplog.set_level("INFO", logger="cmd_mox.ipc._server_core")
    ipc_server = IPCServer(tmp_path / "ipc.sock")
    secret = b'{"token":"secret-value"'

    result = _server_core._request_pipeline(ipc_server, secret)

    response_bytes = result.response_bytes
    assert response_bytes is not None, "Malformed JSON did not return an error frame"
    assert result.correlation_id is None, "Malformed JSON must not carry correlation"
    response = json.loads(response_bytes.decode("utf-8"))
    assert response["exit_code"] == 1, "Malformed JSON must fail"
    assert "could not be parsed" in response["stderr"], "Missing parse diagnostic"
    assert "secret-value" not in caplog.text, "Malformed payload leaked into logs"


def test_request_pipeline_treats_empty_payload_as_closed_connection(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Empty readiness probes are closed connections, not malformed requests."""
    caplog.set_level("INFO", logger="cmd_mox.ipc._server_core")
    ipc_server = IPCServer(tmp_path / "ipc.sock")

    result = _server_core._request_pipeline(ipc_server, b"")

    assert result.response_bytes is None, "An empty connection must not receive a frame"
    assert result.correlation_id is None, (
        "An empty connection must not carry correlation"
    )
    assert "connection closed" in caplog.text, "Closed connection was not identified"
    assert "malformed JSON" not in caplog.text, "Empty read was called malformed JSON"


def test_ipcserver_stop_is_thread_safe(tmp_path: Path) -> None:
    """Stopping the server concurrently should not raise race conditions."""
    server = IPCServer(tmp_path / "ipc.sock")
    server.start()

    # Exceptions raised inside a thread target are printed to stderr and never
    # reach the joining thread, so they must be captured explicitly for the
    # assertions below to have any force.
    failures: list[BaseException] = []

    def stop_and_capture() -> None:
        """Call ``stop`` and capture any exception for the assertions."""
        try:
            server.stop()
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - thread targets must not propagate; the failure is surfaced by the assertion below
            failures.append(exc)

    try:
        threads = [threading.Thread(target=stop_and_capture) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        # Additional stop should be a no-op when the server is already stopped.
        server.stop()

    assert not failures, f"concurrent stop() raised: {failures}"
    assert server._server is None, "stop() should clear the backend reference"
    assert server._thread is None, "stop() should clear the thread reference"


def test_stop_without_a_started_backend_skips_transport_hooks(
    tmp_path: Path,
) -> None:
    """Stopping a never-started server must not hand ``None`` to the hooks.

    The transport hooks receive a concrete backend, so their own bodies work
    with the live type instead of re-deriving the missing-backend case.
    """
    server = IPCServer(tmp_path / "ipc.sock")
    calls: list[str] = []

    def record_stop(backend: object) -> None:
        """Record that the stop hook ran for the given backend."""
        calls.append(f"stop:{backend!r}")

    server._stop_backend = record_stop  # type: ignore[method-assign, ty:invalid-assignment]

    server.stop()

    assert not calls, "hooks ran for a backend that was never created"


def test_stop_joins_the_live_backend_thread(tmp_path: Path) -> None:
    """A started server still joins its backend thread on the way out."""
    server = IPCServer(tmp_path / "ipc.sock")
    backend = typ.cast("socketserver.BaseServer", object())
    thread = threading.Thread(target=lambda: None)
    thread.start()
    server._server = backend
    server._thread = thread
    stopped: list[object] = []

    def record_stop(instance: object) -> None:
        """Record the backend passed to the stop hook."""
        stopped.append(instance)

    server._stop_backend = record_stop  # type: ignore[method-assign, ty:invalid-assignment]

    server.stop()

    assert stopped == [backend], "stop did not forward the live backend"
    assert not thread.is_alive(), "stop did not join the backend thread"


def test_handle_passthrough_default(tmp_path: Path) -> None:
    """Direct passthrough handling should raise when no handler is set."""
    server = IPCServer(tmp_path / "ipc.sock")
    result = PassthroughResult(
        invocation_id="123",
        stdout="out",
        stderr="err",
        exit_code=0,
    )

    with pytest.raises(RuntimeError, match="Unhandled passthrough result"):
        server.handle_passthrough_result(result)


def test_handle_passthrough_handler_exception_propagates_unchanged(
    tmp_path: Path,
) -> None:
    """Passthrough handler exceptions should reach callers by identity."""
    error = ValueError("boom")

    def failing_handler(_result: PassthroughResult) -> Response:
        """Raise the preconstructed error to prove it is not wrapped."""
        raise error

    server = IPCServer(
        tmp_path / "ipc.sock",
        handlers=IPCHandlers(passthrough_handler=failing_handler),
    )
    result = PassthroughResult(
        invocation_id="123",
        stdout="out",
        stderr="err",
        exit_code=0,
    )

    with pytest.raises(ValueError, match="boom") as excinfo:
        server.handle_passthrough_result(result)

    assert excinfo.value is error, "Passthrough failure must not be wrapped"


@pytest.mark.parametrize(
    ("timeout", "accept_timeout", "expected_accept_timeout"),
    [
        pytest.param(1.25, 0.2, 0.2, id="custom_timeouts"),
        pytest.param(5.0, None, min(0.1, 5.0 / 10), id="default_timeouts"),
    ],
)
def test_callback_ipcserver_timeout_keywords(
    tmp_path: Path,
    timeout: float,
    accept_timeout: float | None,
    expected_accept_timeout: float,
) -> None:
    """CallbackIPCServer forwards scalar timeout keywords to the base server."""
    server = CallbackIPCServer(
        tmp_path / "ipc.sock",
        lambda _invocation: Response(),
        lambda _result: Response(),
        timeout=timeout,
        accept_timeout=accept_timeout,
    )

    assert server.timeout == timeout, "timeout was not forwarded"
    assert server.accept_timeout == expected_accept_timeout, (
        "accept_timeout was not derived or forwarded"
    )


def test_callback_server_rejects_non_positive_timeouts(
    tmp_path: Path,
    echo_handler: cabc.Callable[[Invocation], Response],
    passthrough_handler: cabc.Callable[[PassthroughResult], Response],
) -> None:
    """The base server rejects non-positive timeout keywords."""
    with pytest.raises(ValueError, match="timeout must be > 0 and finite"):
        CallbackIPCServer(
            tmp_path / "ipc.sock", echo_handler, passthrough_handler, timeout=0.0
        )

    with pytest.raises(ValueError, match="accept_timeout must be > 0 and finite"):
        CallbackIPCServer(
            tmp_path / "ipc.sock",
            echo_handler,
            passthrough_handler,
            accept_timeout=0.0,
        )


def test_callback_server_rejects_an_unrepresentable_accept_timeout(
    tmp_path: Path,
    echo_handler: cabc.Callable[[Invocation], Response],
    passthrough_handler: cabc.Callable[[PassthroughResult], Response],
) -> None:
    """A poll interval no selector can represent is refused, not clamped.

    ``socketserver`` converts the interval to a millisecond timeout held in a C
    ``int``; a larger value raises ``OverflowError`` in the serving thread. The
    largest representable value is still a valid configuration.
    """
    accepted = CallbackIPCServer(
        tmp_path / "ipc.sock",
        echo_handler,
        passthrough_handler,
        accept_timeout=MAX_ACCEPT_TIMEOUT,
    )
    assert accepted.accept_timeout == MAX_ACCEPT_TIMEOUT, "the limit was rejected"

    with pytest.raises(ValueError, match="accept_timeout must not exceed"):
        CallbackIPCServer(
            tmp_path / "ipc.sock",
            echo_handler,
            passthrough_handler,
            accept_timeout=MAX_ACCEPT_TIMEOUT * 2,
        )
