"""Windows-specific behavioural tests for the named-pipe public API.

These drive :class:`~cmd_mox.ipc.NamedPipeServer` through the same client
helpers a generated shim uses, so the named-pipe transport is exercised end to
end rather than through the shared request pipeline alone.
"""

from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import typing as typ

import pytest

from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    EnvironmentManager,
)
from cmd_mox.ipc import (
    KIND_INVOCATION,
    Invocation,
    IPCHandlers,
    NamedPipeServer,
    PassthroughResult,
    Response,
    invoke_server,
    report_passthrough_result,
    wire,
)
from cmd_mox.ipc.windows import derive_pipe_name
from tests.helpers.ipc_dispatch import dispatch_events

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Named pipes require Windows")


@pytest.fixture
def passthrough_results() -> list[PassthroughResult]:
    """Return the list that the recording passthrough handler appends to.

    Returns
    -------
    list[PassthroughResult]
        A fresh, empty list shared with :func:`passthrough_handler`.
    """
    return []


@pytest.fixture
def passthrough_handler(
    passthrough_results: list[PassthroughResult],
) -> cabc.Callable[[PassthroughResult], Response]:
    """Return a handler that records passthrough results.

    Parameters
    ----------
    passthrough_results : list[PassthroughResult]
        The list the returned handler appends each received result to.

    Returns
    -------
    collections.abc.Callable[[PassthroughResult], Response]
        A handler storing each result and returning a fixed response.
    """

    def handler(result: PassthroughResult) -> Response:
        """Record the received result and return a fixed response.

        Parameters
        ----------
        result : PassthroughResult
            The passthrough result the server delivered over the pipe.

        Returns
        -------
        Response
            A fixed response whose values differ from the defaults, so the
            caller can tell the handler's answer from a fallback.
        """
        passthrough_results.append(result)
        return Response(stdout="passthrough", exit_code=5)

    return handler


def test_named_pipe_server_roundtrip(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NamedPipeServer should echo the command name without handlers."""
    socket_path = pathlib.Path(tmp_path) / "ipc.sock"
    with NamedPipeServer(socket_path, timeout=1.0):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="whoami", args=[], stdin="", env={})
        response = invoke_server(invocation, timeout=1.0)
        assert response.stdout == "whoami", "response.stdout should equal 'whoami'"


def test_named_pipe_server_exports_environment() -> None:
    """Starting NamedPipeServer under EnvironmentManager publishes env vars."""
    original_socket = os.environ.get(CMOX_IPC_SOCKET_ENV)
    original_timeout = os.environ.get(CMOX_IPC_TIMEOUT_ENV)

    with EnvironmentManager() as env:
        assert env.socket_path is not None, "env.socket_path should not be None"
        with NamedPipeServer(env.socket_path, timeout=1.5):
            assert os.environ[CMOX_IPC_SOCKET_ENV] == str(env.socket_path), (
                "os.environ[CMOX_IPC_SOCKET_ENV] should equal str(env.socket_path)"
            )
            assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "1.5", (
                "os.environ[CMOX_IPC_TIMEOUT_ENV] should equal '1.5'"
            )

    assert os.environ.get(CMOX_IPC_SOCKET_ENV) == original_socket, (
        "os.environ.get(CMOX_IPC_SOCKET_ENV) should equal original_socket"
    )
    assert os.environ.get(CMOX_IPC_TIMEOUT_ENV) == original_timeout, (
        "os.environ.get(CMOX_IPC_TIMEOUT_ENV) should equal original_timeout"
    )


def test_named_pipe_server_passthrough_default_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unhandled passthrough results should answer with an error response."""
    socket_path = tmp_path / "ipc.sock"

    with NamedPipeServer(socket_path, timeout=1.0):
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


def test_named_pipe_server_passthrough_handler(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    passthrough_handler: cabc.Callable[[PassthroughResult], Response],
    passthrough_results: list[PassthroughResult],
) -> None:
    """Passthrough results should reach the configured handler over the pipe."""
    socket_path = tmp_path / "ipc.sock"

    with NamedPipeServer(
        socket_path,
        timeout=1.0,
        handlers=IPCHandlers(passthrough_handler=passthrough_handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        result = PassthroughResult(
            invocation_id="123",
            stdout="out",
            stderr="err",
            exit_code=0,
        )
        response = report_passthrough_result(result, timeout=1.0)

    assert passthrough_results == [result], "handler must receive the result intact"
    assert response.stdout == "passthrough", (
        "response.stdout should equal 'passthrough'"
    )
    assert response.exit_code == 5, "response.exit_code should equal 5"


def test_named_pipe_server_handler_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handler exceptions should surface as error responses over the pipe."""
    socket_path = tmp_path / "ipc.sock"

    def handler(_invocation: Invocation) -> Response:
        """Fail so the server must convert the exception into a response.

        Parameters
        ----------
        _invocation : Invocation
            The invocation the server forwarded. Unused: the test only needs
            the handler to raise.

        Raises
        ------
        RuntimeError
            Always, with a message the test asserts on.
        """
        msg = "handler failed"
        raise RuntimeError(msg)

    with NamedPipeServer(
        socket_path,
        timeout=1.0,
        handlers=IPCHandlers(handler=handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        invocation = Invocation(command="cmd", args=[], stdin="", env={})
        response = invoke_server(invocation, timeout=1.0)

    assert response.exit_code == 1, "response.exit_code should equal 1"
    assert "handler failed" in response.stderr, (
        "'handler failed' should be in response.stderr"
    )
    assert isinstance(response.stdout, str), "stdout must be a string"
    assert not response.stdout, "Unexpected response.stdout"


def test_named_pipe_server_passthrough_handler_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Passthrough exceptions keep their class over the named pipe."""
    caplog.set_level("INFO", logger="cmd_mox.ipc._server_core")
    socket_path = tmp_path / "ipc.sock"

    def failing_handler(_result: PassthroughResult) -> Response:
        """Raise ValueError so the server must convert it into a response."""
        raise ValueError("boom")

    with NamedPipeServer(
        socket_path,
        timeout=1.0,
        handlers=IPCHandlers(passthrough_handler=failing_handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        result = PassthroughResult(
            invocation_id="123",
            stdout="out",
            stderr="err",
            exit_code=0,
        )
        response = report_passthrough_result(result, timeout=1.0)

    assert response.exit_code == 1, "A failure must exit non-zero"
    assert response.stderr == "boom", "The message must reach the shim unchanged"
    assert not response.stdout, "A failure must not emit stdout"
    [event] = dispatch_events(caplog)
    assert event["error_category"] == "ValueError", "Real exception class lost"


def test_stalled_handler_commits_its_effect_before_the_client_budget_expires(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply past the shared budget never reaches the client, but the effect stays.

    The handler outlives the budget the server and the client both use, so each
    call raises :class:`TimeoutError` rather than returning the late reply, and
    a retry repeats the handler's committed effect as a second dispatch.
    """
    socket_path = tmp_path / "ipc.sock"
    budget = 0.4
    handled: list[str | None] = []

    def handler(invocation: Invocation) -> Response:
        """Commit the effect, then answer too late for the budget."""
        handled.append(invocation.invocation_id)
        time.sleep(1.5)
        return Response(stdout="late")

    with NamedPipeServer(
        socket_path,
        timeout=budget,
        handlers=IPCHandlers(handler=handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        for attempt in range(2):
            with pytest.raises(TimeoutError):
                invoke_server(
                    Invocation(
                        command="cmd",
                        args=[],
                        stdin="",
                        env={},
                        invocation_id=f"attempt-{attempt}",
                    ),
                    timeout=budget,
                )

    assert handled == ["attempt-0", "attempt-1"], (
        "each retry must reach the handler as a distinct invocation"
    )


def test_named_pipe_server_round_trips_a_large_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply larger than one pipe buffer arrives whole over a real pipe.

    The transport queues the reply as one overlapped write and waits for the
    peer to close, so a payload spanning several buffer-sized reads must still
    round trip unchanged.
    """
    socket_path = tmp_path / "ipc.sock"
    payload = "y" * (256 * 1024)
    handled: list[str] = []

    def handler(invocation: Invocation) -> Response:
        """Record the invocation and answer with the large payload."""
        handled.append(invocation.command)
        return Response(stdout=payload)

    with NamedPipeServer(
        socket_path,
        timeout=2.0,
        handlers=IPCHandlers(handler=handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        response = invoke_server(
            Invocation(command="large", args=[], stdin="", env={}),
            timeout=2.0,
        )

    assert handled == ["large"], "the handler did not serve the request"
    assert response.stdout == payload, "the large reply was truncated or altered"


def _invocation_envelope(command: str) -> bytes:
    """Return a valid invocation request envelope for a raw peer to send.

    A bare JSON object is rejected before dispatch, so the handler could never
    run; this builds the same envelope the repository client sends.

    Returns
    -------
    bytes
        The UTF-8 request envelope, ready to write to the pipe.
    """
    return json.dumps({
        **wire.invocation_to_payload(
            Invocation(command=command, args=[], stdin="", env={}, invocation_id="raw")
        ),
        "kind": KIND_INVOCATION,
        "correlation_id": "raw-peer",
    }).encode("utf-8")


def _raw_peer_thread(
    pipe_name: str,
    request: bytes,
    sent: threading.Event,
    release: threading.Event,
) -> threading.Thread:
    """Build a daemon thread that sends *request* and then never reads.

    It signals *sent* once the request is written, then blocks on *release*
    while holding the pipe open and unread, so a reply write against it
    genuinely stalls. The handle is closed only when the thread is released.

    Returns
    -------
    threading.Thread
        The unstarted peer thread.
    """
    win32file = pytest.importorskip("win32file")
    win32pipe = pytest.importorskip("win32pipe")

    def serve() -> None:
        """Write the request, hold the pipe open until released, then close it."""
        handle = win32file.CreateFile(
            pipe_name,
            win32file.GENERIC_READ | win32file.GENERIC_WRITE,
            0,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )
        try:
            win32pipe.SetNamedPipeHandleState(
                handle, win32pipe.PIPE_READMODE_MESSAGE, None, None
            )
            win32file.WriteFile(handle, request)
            sent.set()
            # Hold the pipe open and unread until the test releases us. The
            # bound only guards against a hung test; every assertion completes
            # far sooner, and the finally below still closes the handle.
            release.wait(30.0)
        finally:
            win32file.CloseHandle(handle)

    return threading.Thread(target=serve, daemon=True)


def _wait_for_dispatch(released: list[str], timeout: float) -> None:
    """Wait until the server has dispatched the request to its handler."""
    deadline = time.monotonic() + timeout
    while released != ["cmd"] and time.monotonic() < deadline:
        time.sleep(0.01)


def test_a_peer_that_sends_without_reading_holds_its_slot_only_until_the_deadline(
    tmp_path: pathlib.Path,
) -> None:
    """A client that sends a request but never reads cannot pin a worker.

    The reply write and its peer-close probe are bounded by the reply deadline
    and the shutdown event, so a peer that stops reading must not hold the
    worker, the client slot, or ``stop()`` indefinitely. This drives a raw
    handle rather than the repository client, because the repository client
    always reads its reply.
    """
    pytest.importorskip("pywintypes")

    socket_path = tmp_path / "ipc.sock"
    sent = threading.Event()
    # The peer holds its handle open and unread until ``release`` is set, so the
    # reply write really stalls against a live-but-idle peer while stop() runs.
    release = threading.Event()
    reply = "z" * (256 * 1024)
    released: list[str] = []

    def handler(invocation: Invocation) -> Response:
        """Record the dispatch and answer with a reply larger than one buffer."""
        released.append(invocation.command)
        return Response(stdout=reply)

    server = NamedPipeServer(
        socket_path, timeout=0.5, handlers=IPCHandlers(handler=handler)
    )
    server.start()
    peer = _raw_peer_thread(
        derive_pipe_name(socket_path), _invocation_envelope("cmd"), sent, release
    )
    peer.start()
    try:
        assert sent.wait(5.0), "the peer did not send its request"
        _wait_for_dispatch(released, timeout=5.0)
        started = time.monotonic()
        server.stop()
        elapsed = time.monotonic() - started
    finally:
        # Release the peer only now: a worker stuck draining its reply write is
        # waiting for the peer to read or close, so holding the peer open while
        # asserting worker exit would deadlock. Closing it lets the drain settle,
        # and the second stop joins the worker that drain released.
        release.set()
        peer.join(5.0)
        server.stop()

    assert released == ["cmd"], "the handler did not run"
    # ``stop()`` joins client workers within its own ``timeout``; the reply
    # deadline and the shutdown event end the I/O wait so the join returns well
    # under the test's ceiling. After the peer closes, a second stop finds no
    # live worker, confirming the first bounded stop released the slot.
    assert elapsed < 5.0, "stop() waited past its bound for a non-reading peer"
    stopped_again = time.monotonic()
    server.stop()
    assert time.monotonic() - stopped_again < 1.0, (
        "a worker was still running after the bounded stop"
    )
