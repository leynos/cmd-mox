"""Behavioural tests for shim execution through the IPC server."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import threading
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

import pytest

from cmd_mox import EnvironmentManager, IPCServer, create_shims
from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    temporary_env,
)
from cmd_mox.ipc import Invocation, PassthroughResult, Response, _observability
from cmd_mox.ipc._server_core import _encode_response
from cmd_mox.ipc.server import CallbackIPCServer
from cmd_mox.ipc.wire import response_from_payload
from cmd_mox.unittests.test_invocation_journal import _shim_cmd_path

pytestmark = [pytest.mark.requires_unix_sockets]


def _execute_shim(
    env: EnvironmentManager,
    command: str,
    *,
    check: bool,
) -> subprocess.CompletedProcess[str]:
    """Execute a generated shim with the requested failure contract.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed process from running the shim.
    """
    shim_path = _shim_cmd_path(env, command)
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - the test executes a command path prepared by the test harness
        [str(shim_path)],
        capture_output=True,
        text=True,
        check=check,
    )


def _run_shim(
    env: EnvironmentManager, command: str
) -> subprocess.CompletedProcess[str]:
    """Execute *command* through its generated shim.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed process from running the shim.
    """
    return _execute_shim(env, command, check=True)


def _run_unserved_shim(
    env: EnvironmentManager, command: str
) -> subprocess.CompletedProcess[str]:
    """Execute *command* through a shim without an available IPC server.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed process from running the unserved shim.
    """
    assert env.shim_dir is not None, "env.shim_dir should not be None"
    create_shims(env.shim_dir, [command])
    return _execute_shim(env, command, check=False)


def _invoke_command_via_ipc(
    env: EnvironmentManager,
    command: str,
    *,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Start an IPC server and run *command* through its shim.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed process from running the shim against the server.
    """
    assert env.shim_dir is not None, "env.shim_dir should not be None"
    socket_path = env.socket_path
    assert socket_path is not None, "socket_path should not be None"
    server_timeout = timeout if timeout is not None else 5.0

    with IPCServer(socket_path, timeout=server_timeout):
        create_shims(env.shim_dir, [command])

        expected_timeout = str(server_timeout)
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(socket_path), (
            "os.environ[CMOX_IPC_SOCKET_ENV] should equal str(socket_path)"
        )
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == expected_timeout, (
            "os.environ[CMOX_IPC_TIMEOUT_ENV] should equal expected_timeout"
        )

        return _run_shim(env, command)


def _run_shim_against_socket_peer(
    env: EnvironmentManager,
    command: str,
    *,
    response_bytes: bytes | None,
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run a generated shim against a peer that replies or stalls.

    Elapsed time starts when the peer receives the request so interpreter
    startup does not affect the IPC timeout assertion.

    Returns
    -------
    tuple[subprocess.CompletedProcess[str], float]
        The subprocess result and its elapsed wall-clock duration in seconds.
    """
    assert env.shim_dir is not None, "env.shim_dir should not be None"
    socket_path = env.socket_path
    assert socket_path is not None, "socket_path should not be None"
    create_shims(env.shim_dir, [command])

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(1)
    accepted = threading.Event()
    release = threading.Event()
    request_received_at: list[float] = []

    def serve() -> None:
        """Receive the shim request and send its reply or hold the peer open."""
        try:
            connection, _address = listener.accept()
            with connection:
                while connection.recv(64 * 1024):
                    pass
                request_received_at.append(time.monotonic())
                accepted.set()
                if response_bytes is None:
                    release.wait(2.0)
                else:
                    connection.sendall(response_bytes)
        except OSError:
            # The shim closes the connection after a timeout or decoded reply.
            pass

    server_thread = threading.Thread(target=serve, daemon=True)
    server_thread.start()
    try:
        # Keep a bounded watchdog for instrumented shim startup.
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - the test executes a generated shim path
            [str(_shim_cmd_path(env, command))],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=10.0,
        )
    finally:
        release.set()
        listener.close()
        server_thread.join(timeout=1.0)

    assert accepted.is_set(), "Unix peer did not receive a complete shim request"
    assert not server_thread.is_alive(), "Unix peer did not stop"
    assert request_received_at, "Unix peer did not record request receipt"
    return result, time.monotonic() - request_received_at[0]


def test_shim_invokes_via_ipc() -> None:
    """End-to-end shim invocation using the IPC server."""
    with EnvironmentManager() as env:
        result = _invoke_command_via_ipc(env, "foo")
        assert result.stdout.strip() == "foo", (
            "result.stdout.strip() should equal 'foo'"
        )
        assert not result.stderr, "Unexpected result.stderr"
        assert result.returncode == 0, "result.returncode should equal 0"


def test_ipc_server_exports_custom_timeout() -> None:
    """Starting the server with a custom timeout updates the environment."""
    with EnvironmentManager() as env:
        result = _invoke_command_via_ipc(env, "qux", timeout=1.25)
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "1.25", (
            "os.environ[CMOX_IPC_TIMEOUT_ENV] should equal '1.25'"
        )
        assert result.stdout.strip() == "qux", (
            "result.stdout.strip() should equal 'qux'"
        )


def test_shim_errors_when_socket_unset() -> None:
    """Shim prints an error if IPC socket env var is missing."""
    with EnvironmentManager() as env:
        os.environ.pop(CMOX_IPC_SOCKET_ENV, None)
        result = _run_unserved_shim(env, "bar")
        assert not result.stdout, "Unexpected result.stdout"
        assert result.stderr.strip() == "IPC socket not specified", (
            "result.stderr.strip() should equal 'IPC socket not specified'"
        )
        assert result.returncode == 1, "result.returncode should equal 1"


def test_shim_errors_on_invalid_timeout() -> None:
    """Shim prints an error if timeout env var is invalid."""
    with EnvironmentManager() as env:
        # End the overrides before the manager restores its snapshot, so the
        # deleted socket path cannot outlive the temporary environment.
        with temporary_env({
            CMOX_IPC_SOCKET_ENV: "dummy",
            CMOX_IPC_TIMEOUT_ENV: "nan",
        }):
            result = _run_unserved_shim(env, "baz")
        assert not result.stdout, "Unexpected result.stdout"
        assert result.stderr == "IPC error: invalid CMOX_IPC_TIMEOUT\n", (
            "Shim did not emit the bounded invalid-timeout diagnostic"
        )
        assert result.returncode == 1, "result.returncode should equal 1"


def test_generated_shim_reports_server_rejection() -> None:
    """A rejection response crosses the Unix socket into the shim diagnostic."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=1.0)
        response_bytes = _encode_response(
            Response(stderr="IPC request payload failed validation\n", exit_code=1)
        )

        result, elapsed = _run_shim_against_socket_peer(
            env,
            "rejected-command",
            response_bytes=response_bytes,
        )

    assert result.returncode == 1, "Shim did not preserve the rejection status"
    assert result.stderr == "IPC request payload failed validation\n", (
        "Shim did not print the server rejection diagnostic"
    )
    assert elapsed < 1.5, "Shim exceeded the test peer's bounded response time"


def _run_marker_shim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    response_bytes: bytes,
) -> tuple[subprocess.CompletedProcess[str], float, Path]:
    """Run a shim whose command would touch a marker if it executed.

    Returns
    -------
    tuple[subprocess.CompletedProcess[str], float, Path]
        The shim result, its elapsed duration, and the marker path.
    """
    marker = tmp_path / "marker"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = "marker-command"
    script = bin_dir / command
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with EnvironmentManager() as env:
        # Let the manager own the IPC variables: ``monkeypatch`` would capture
        # the manager's values and restore a socket path that no longer exists.
        env.export_ipc_environment(timeout=1.0)
        result, elapsed = _run_shim_against_socket_peer(
            env,
            command,
            response_bytes=response_bytes,
        )
    return result, elapsed, marker


@pytest.mark.parametrize(
    "passthrough",
    [
        pytest.param({"invocation_id": "abc"}, id="missing-lookup-path"),
        pytest.param(
            {
                "invocation_id": "abc",
                "lookup_path": "/bin/echo",
                "timeout": "soon",
            },
            id="wrong-timeout",
        ),
    ],
)
def test_generated_shim_rejects_malformed_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    passthrough: dict[str, object],
) -> None:
    """A malformed directive exits non-zero before the real command runs."""
    response_bytes = json.dumps({
        "stdout": "",
        "stderr": "",
        "exit_code": 0,
        "env": {},
        "passthrough": passthrough,
    }).encode()

    result, elapsed, marker = _run_marker_shim(monkeypatch, tmp_path, response_bytes)

    assert result.returncode == 1, "Malformed directive did not fail the shim"
    assert result.stderr == "IPC error: IPC operation failed\n", (
        "Shim did not print the bounded IPC diagnostic"
    )
    assert not marker.exists(), "The real command ran despite a malformed directive"
    assert elapsed < 1.5, "Shim exceeded the test peer's bounded response time"


@pytest.mark.parametrize(
    "response_bytes",
    [
        pytest.param(
            b'{"stdout": "", "stderr": "", "exit_code": 0, '
            b'"passthrough": {"invocation_id": "a", "lookup_path": "/bin/echo"}, '
            b'"passthrough": null}',
            id="duplicate-passthrough-key",
        ),
        pytest.param(
            b'{"stdout": "", "exit_code": ' + b"9" * 5_000 + b"}",
            id="oversized-integer",
        ),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="excessive-nesting"),
    ],
)
def test_generated_shim_rejects_unbounded_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    response_bytes: bytes,
) -> None:
    """An unbounded reply exits non-zero before the real command runs."""
    result, elapsed, marker = _run_marker_shim(monkeypatch, tmp_path, response_bytes)

    assert result.returncode == 1, "Unbounded reply did not fail the shim"
    assert result.stderr == "IPC error: IPC operation failed\n", (
        "Shim did not print the bounded IPC diagnostic"
    )
    assert not marker.exists(), "The real command ran despite an unbounded reply"
    assert elapsed < 1.5, "Shim exceeded the test peer's bounded response time"


def test_generated_shim_reports_unix_response_timeout() -> None:
    """A real Unix peer that withholds its reply produces a bounded IPC error."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=0.2)

        result, elapsed = _run_shim_against_socket_peer(
            env,
            "stalled-command",
            response_bytes=None,
        )

    assert result.returncode == 1, "Timed-out shim did not exit non-zero"
    assert result.stderr.startswith("IPC error: "), (
        "Timed-out shim did not print a controlled IPC diagnostic"
    )
    assert elapsed < 1.5, "Shim exceeded its configured IPC timeout by too much"


def test_raw_malformed_request_gets_a_rejection_frame(
    caplog: pytest.LogCaptureFixture, short_unix_socket_path: Path
) -> None:
    """Malformed wire bytes receive an error frame through the real server."""
    caplog.set_level(logging.INFO, logger="cmd_mox.ipc._server_core")

    socket_path = short_unix_socket_path
    with (
        IPCServer(socket_path),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
    ):
        client.connect(str(socket_path))
        client.sendall(b"private malformed payload")
        client.shutdown(socket.SHUT_WR)
        response_chunks: list[bytes] = []
        while chunk := client.recv(1024):
            response_chunks.append(chunk)

    response = response_from_payload(json.loads(b"".join(response_chunks)))
    assert response.stderr == "IPC request could not be parsed\n", (
        "Malformed request did not receive the bounded server diagnostic"
    )
    assert response.exit_code == 1, "Malformed request did not receive failure status"
    assert "private malformed payload" not in caplog.text, (
        "Server logging leaked malformed request content"
    )


def test_environment_manager_warns_when_shim_replaced(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Replacing ``shim_dir`` leaves both directories and emits a warning."""
    replacement = tmp_path / "replacement"
    replacement.mkdir()

    original: Path | None = None
    with (
        caplog.at_level(logging.WARNING, logger="cmd_mox.environment"),
        EnvironmentManager() as env,
    ):
        assert env.shim_dir is not None, "env.shim_dir should not be None"
        original = env.shim_dir
        env.shim_dir = replacement

    assert original is not None, "original should not be None"
    assert original.exists(), "Expected original.exists()"
    assert replacement.exists(), "Expected replacement.exists()"
    # The manager should drop ownership of the replacement directory when skipping.
    assert env.shim_dir is None, "env.shim_dir should be None"
    assert any(
        record.levelno == logging.WARNING
        and record.message.startswith(
            "Skipping cleanup for original temporary directory"
        )
        for record in caplog.records
    ), caplog.text


#: Budget a shim anchors once at start-up for both stdin capture and IPC.
_SHARED_BUDGET_SECONDS = 10.0
#: Time the shim's stdin stays open, spending part of that budget.
_STDIN_HOLD_SECONDS = 5.0
#: Per-connection budget used where a handler deliberately outlives it.
_STALLED_BUDGET_SECONDS = 0.5
#: Handler delay that guarantees the reply arrives after the budget expires.
_STALLED_HANDLER_SECONDS = 1.2


def _reject_passthrough(result: PassthroughResult) -> Response:
    """Fail a passthrough result; these tests never issue one.

    Raises
    ------
    AssertionError
        Always, naming the unexpected invocation.
    """
    msg = f"unexpected passthrough result for {result.invocation_id}"
    raise AssertionError(msg)


def _run_shim_with_delayed_stdin(
    env: EnvironmentManager,
    command: str,
    *,
    hold_seconds: float,
) -> subprocess.CompletedProcess[str]:
    """Run *command* through its shim with stdin held open for *hold_seconds*.

    Keeping the pipe open is what makes partial budget use observable: the
    capture returns only when the writer closes it, so the IPC request inherits
    whatever the one start-up budget has left.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed process from running the shim.
    """
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - the test executes a command path prepared by the test harness
        [str(_shim_cmd_path(env, command))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdin is not None, "process.stdin should not be None"
        stdin = process.stdin

        def close_after_hold() -> None:
            """Close the shim's stdin once the hold elapses."""
            time.sleep(hold_seconds)
            with contextlib.suppress(OSError):
                # The shim may have exited before the writer gets here.
                stdin.close()

        writer = threading.Thread(target=close_after_hold, daemon=True)
        writer.start()
        try:
            returncode = process.wait(timeout=30.0)
        finally:
            writer.join(timeout=hold_seconds + 5.0)

        # ``communicate`` cannot serve here: the writer thread owns stdin.
        assert process.stdout is not None, "process.stdout should not be None"
        assert process.stderr is not None, "process.stderr should not be None"
        stdout = process.stdout.read()
        stderr = process.stderr.read()
    return subprocess.CompletedProcess(process.args, returncode, stdout, stderr)


def _wait_until(predicate: cabc.Callable[[], bool], *, timeout: float) -> bool:
    """Poll *predicate* until it holds or *timeout* elapses.

    Returns
    -------
    bool
        Whether the predicate held before the timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.mark.parametrize(
    ("handler_delay", "succeeds"),
    [
        pytest.param(0.0, True, id="reply-inside-the-remaining-budget"),
        # 8 s fits a budget renewed after the 5 s capture, but not the ~5 s the
        # one start-up budget leaves behind, so this row fails only when the
        # capture and the exchange share the deadline. The three-second gap
        # between the remaining budget and the delay absorbs interpreter
        # start-up delays on a loaded host.
        pytest.param(8.0, False, id="reply-after-stdin-spent-the-budget"),
    ],
)
def test_shim_stdin_and_ipc_draw_on_the_same_budget(
    handler_delay: float, *, succeeds: bool
) -> None:
    """Stdin capture and the IPC exchange share one start-up deadline.

    The shim anchors a single deadline before capturing stdin. A handler that
    would fit a fresh budget therefore fails once the capture has spent part of
    it, while a prompt handler still succeeds with the remainder.
    """
    handled: list[str] = []

    def handler(invocation: Invocation) -> Response:
        """Record the invocation and answer after *handler_delay*."""
        handled.append(invocation.command)
        if handler_delay:
            time.sleep(handler_delay)
        return Response(stdout="handled\n")

    with EnvironmentManager() as env:
        socket_path = env.socket_path
        assert socket_path is not None, "socket_path should not be None"
        with CallbackIPCServer(
            socket_path,
            handler,
            _reject_passthrough,
            timeout=_SHARED_BUDGET_SECONDS,
        ):
            assert env.shim_dir is not None, "env.shim_dir should not be None"
            create_shims(env.shim_dir, ["shared-budget"])
            result = _run_shim_with_delayed_stdin(
                env, "shared-budget", hold_seconds=_STDIN_HOLD_SECONDS
            )

    assert handled == ["shared-budget"], "the handler did not run exactly once"
    if succeeds:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "handled", "the reply did not reach the shim"
        assert not result.stderr, "the shim reported an unexpected diagnostic"
    else:
        assert result.returncode == 1, "an expired budget did not fail the shim"
        assert result.stderr.startswith("IPC error: "), (
            "the shim did not print a bounded IPC diagnostic"
        )
        assert not result.stdout, "a withheld reply still printed to stdout"


def test_withheld_reply_keeps_the_committed_effect_and_the_retry_repeats_it() -> None:
    """A spent reply budget withholds the answer, never the handler's effect.

    The shim exits after the timeout, so a retry is a second dispatch. Each
    dispatch commits its effect and each reply is dropped by the server once
    the connection budget is spent.
    """
    handled: list[str | None] = []

    def handler(invocation: Invocation) -> Response:
        """Commit the effect, then answer too late for the budget."""
        handled.append(invocation.invocation_id)
        time.sleep(_STALLED_HANDLER_SECONDS)
        return Response(stdout="late\n")

    with (
        EnvironmentManager() as env,
        _observability.capture_ipc_events() as events,
    ):
        assert env.shim_dir is not None, "env.shim_dir should not be None"
        socket_path = env.socket_path
        assert socket_path is not None, "socket_path should not be None"
        with CallbackIPCServer(
            socket_path,
            handler,
            _reject_passthrough,
            timeout=_STALLED_BUDGET_SECONDS,
        ):
            create_shims(env.shim_dir, ["committed"])
            results = [
                _execute_shim(env, "committed", check=False),
                _execute_shim(env, "committed", check=False),
            ]
            # The category must name the spent budget: a write attempted on the
            # vanished client would report a connection error instead, which
            # would mean the server had not re-drawn its deadline first.
            dropped = _wait_until(
                lambda: (
                    sum(
                        event.operation == "ipc.server.connection"
                        and event.outcome == "response_dropped"
                        and event.error_category == "timeout"
                        for event in events
                    )
                    == 2
                ),
                timeout=5.0,
            )

    assert [result.returncode for result in results] == [1, 1], (
        "a spent budget did not fail both shim runs"
    )
    for result in results:
        assert result.stderr.startswith("IPC error: "), (
            "a spent budget did not produce a bounded diagnostic"
        )
        assert not result.stdout, "a withheld reply still printed to stdout"
    assert len(handled) == 2, "the retry did not reach the handler"
    assert len(set(handled)) == 2, "the retry reused the first invocation"
    assert dropped, "the server did not report the dropped replies"


def test_idle_stop_latency_follows_the_configured_accept_interval(
    short_unix_socket_path: Path,
) -> None:
    """An idle ``stop()`` waits for the configured poll interval, not the default.

    ``timeout=10.0`` would derive a 0.1 s interval on its own, so a measurement
    well above that can only come from the configured 1.0 s value. The short
    settle lets the readiness probe connection drain first; stopping while it
    is still pending would measure that one immediate accept rather than the
    idle poll.
    """
    server = CallbackIPCServer(
        short_unix_socket_path,
        lambda _invocation: Response(),
        _reject_passthrough,
        timeout=10.0,
        accept_timeout=1.0,
    )
    server.start()
    time.sleep(0.2)
    started = time.monotonic()
    server.stop()
    elapsed = time.monotonic() - started

    assert elapsed >= 0.5, (
        f"stop() took {elapsed:.3f}s: the accept loop did not poll at the "
        "configured 1.0s interval"
    )
    assert elapsed < 3.0, (
        f"stop() took {elapsed:.3f}s: the serving thread did not stop promptly"
    )
