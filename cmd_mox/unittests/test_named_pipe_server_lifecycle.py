"""Server construction, readiness, and shutdown lifecycle tests.

The Windows named-pipe transport cannot run on POSIX, so these tests inject the
scriptable fakes and force the platform flag where the production code branches.
"""

from __future__ import annotations

import dataclasses as dc
import pathlib
import typing as typ

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox.domain import Invocation, PassthroughResult, Response
from cmd_mox.ipc.named_pipe import (
    CallbackNamedPipeServer,
    NamedPipeServer,
)
from cmd_mox.ipc.windows import (
    ERROR_FILE_NOT_FOUND,
    derive_pipe_name,
)
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    UNEXPECTED_WINERROR,
    FakeEventHandle,
    FakeNamedPipeBackend,
    FakePyWinTypes,
    FakeWin32Event,
    FakeWin32File,
    FakeWin32Pipe,
    FakeWinError,
    PatchWin32,
    build_state,
    closed_pipe_handles,
    fake_backend_fixture,
    patch_win32_fixture,
    windows_platform_fixture,
)

if typ.TYPE_CHECKING:
    import threading


def _echo(invocation: Invocation) -> Response:
    """Return the command name as stdout.

    Returns
    -------
    Response
        A response echoing the invoked command.
    """
    return Response(stdout=invocation.command)


def _ack(_result: PassthroughResult) -> Response:
    """Acknowledge a passthrough result.

    Returns
    -------
    Response
        A fixed acknowledgement response.
    """
    return Response(stdout="ack")


class _ReadyEventDouble:
    """Readiness event that records its wait and rejects an unbounded one."""

    def __init__(self, results: list[bool]) -> None:
        """Script the readiness results returned by successive waits."""
        self._results = list(results)
        self.timeouts: list[float | None] = []
        self.is_signalled = False

    def wait(self, timeout: float | None) -> bool:
        """Record the timeout and return the next scripted result."""
        assert timeout is not None, "the readiness wait was unbounded"
        self.timeouts.append(timeout)
        assert self._results, "readiness was awaited more than once"
        return self._results.pop(0)

    def set(self) -> None:
        """Record that the readiness event was signalled."""
        self.is_signalled = True

    def is_set(self) -> bool:
        """Report whether the readiness event has been signalled."""
        return self.is_signalled


def test_named_pipe_server_requires_windows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Constructing the server without the Windows flag should fail fast."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)
    with pytest.raises(RuntimeError) as excinfo:
        NamedPipeServer(tmp_path / "ipc.sock")

    assert str(excinfo.value) == "NamedPipeServer is only available on Windows", (
        "the platform guard message changed"
    )


@pytest.mark.usefixtures("windows_platform")
def test_named_pipe_server_defaults_to_a_five_second_timeout(
    tmp_path: pathlib.Path,
) -> None:
    """The constructor's default timeout is the documented five seconds."""
    server = NamedPipeServer(tmp_path / "ipc.sock")

    assert server.timeout == pytest.approx(5.0), "the default timeout changed"


@pytest.mark.usefixtures("windows_platform")
def test_named_pipe_server_derives_pipe_name(tmp_path: pathlib.Path) -> None:
    """The server derives its pipe name from the socket path."""
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=1.0)

    assert server._pipe_name == derive_pipe_name(server.socket_path), "name mismatch"
    assert server._prepare_backend_start() is None, "start hook should be inert"


@pytest.mark.usefixtures("windows_platform")
def test_create_backend_builds_unstarted_daemon_thread(tmp_path: pathlib.Path) -> None:
    """Backend creation returns a state and an unstarted daemon thread."""
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=1.0, accept_timeout=0.5)

    state, thread = server._create_backend()

    assert state.pipe_name == server._pipe_name, "state uses a different pipe name"
    assert state.outer is server, "state does not reference its server"
    assert state.accept_timeout == pytest.approx(0.5), "accept timeout not forwarded"
    assert thread.daemon, "backend thread should be a daemon"
    assert not thread.is_alive(), "backend thread should not be started yet"


@pytest.mark.usefixtures("windows_platform")
def test_wait_until_ready_tolerates_missing_backend(tmp_path: pathlib.Path) -> None:
    """Waiting without a backend is a no-op."""
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=1.0)

    assert server._wait_until_ready() is None, "missing backend should be tolerated"


@dc.dataclass(slots=True, frozen=True)
class _ReadinessCase:
    """Scripted readiness outcome and the expected startup result."""

    results: list[bool]
    startup_failed: bool
    expected_reason: str | None


@pytest.mark.usefixtures("windows_platform")
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _ReadinessCase(results=[True], startup_failed=False, expected_reason=None),
            id="ready",
        ),
        pytest.param(
            _ReadinessCase(
                results=[True],
                startup_failed=True,
                expected_reason="failed to create its first pipe instance",
            ),
            id="creation-failed",
        ),
        pytest.param(
            _ReadinessCase(
                results=[False],
                startup_failed=False,
                expected_reason="not accepting connections within timeout",
            ),
            id="timed-out",
        ),
    ],
)
def test_wait_until_ready_uses_one_bounded_wait(
    tmp_path: pathlib.Path,
    patch_win32: PatchWin32,
    case: _ReadinessCase,
) -> None:
    """Readiness waits once for the configured timeout and reports the cause."""
    patch_win32(FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND)))
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=0.75)
    state = build_state()
    ready = _ReadyEventDouble(case.results)
    state.ready_event = typ.cast("threading.Event", ready)
    state.startup_failed = case.startup_failed
    server._server = state

    if case.expected_reason is None:
        assert server._wait_until_ready() is None, "a ready state should not raise"
        assert not state.stop_event.is_set(), "a ready server was stopped"
    else:
        with pytest.raises(RuntimeError) as excinfo:
            server._wait_until_ready()
        expected = f"Named pipe {server._pipe_name} {case.expected_reason}"
        assert str(excinfo.value) == expected, "the startup failure reason changed"
        assert state.stop_event.is_set(), "the backend should be stopped"

    assert ready.timeouts == [0.75], "readiness did not use the server timeout"


@pytest.mark.usefixtures("windows_platform")
def test_accept_failure_at_startup_is_reported_to_the_waiting_starter(
    patch_win32: PatchWin32,
) -> None:
    """A server whose first pipe instance fails must not report a clean start."""
    patch_win32(
        win32pipe=FakeWin32Pipe(handles=[FakeWinError(UNEXPECTED_WINERROR)]),
        win32event=FakeWin32Event(),
    )
    server = NamedPipeServer(pathlib.Path("ipc.sock"), timeout=1.0)

    with pytest.raises(RuntimeError, match="failed to create its first pipe instance"):
        server.start()

    state = server._server
    assert state is not None, "state was discarded"
    assert state.startup_failed, "failure was not recorded"


@pytest.mark.usefixtures("windows_platform")
def test_stop_backend_stops_state_and_joins_clients(
    tmp_path: pathlib.Path, patch_win32: PatchWin32
) -> None:
    """Stopping the backend halts the accept loop and joins client threads."""
    patch_win32(FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND)))
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=1.0)
    state = build_state()

    server._stop_backend(state)

    assert state.stop_event.is_set(), "stop event was not set"
    assert state.ready_event.is_set(), "ready event was not released"


@pytest.mark.usefixtures("windows_platform")
def test_stop_backend_forwards_the_server_timeout_to_the_join(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client join is bounded by the server's configured timeout."""
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=1.25)
    state = build_state()
    calls: list[object] = []
    monkeypatch.setattr(state, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(
        state, "join_clients", lambda timeout: calls.append(("join", timeout))
    )

    server._stop_backend(state)

    assert calls == ["stop", ("join", 1.25)], (
        "the join did not receive the server timeout"
    )


@pytest.mark.usefixtures("windows_platform")
@pytest.mark.parametrize(
    ("timeout", "accept_timeout"),
    [(5.0, None), (2.0, 0.25)],
    ids=["default-timeouts", "explicit-timeouts"],
)
def test_callback_named_pipe_server_wires_handlers(
    tmp_path: pathlib.Path, timeout: float, accept_timeout: float | None
) -> None:
    """The callback variant forwards handlers and timeout keywords."""
    server = CallbackNamedPipeServer(
        tmp_path / "ipc.sock",
        _echo,
        _ack,
        timeout=timeout,
        accept_timeout=accept_timeout,
    )

    invocation = Invocation(command="whoami", args=[], stdin="", env={})
    result = PassthroughResult(invocation_id="id", stdout="", stderr="", exit_code=0)
    assert server.handle_invocation(invocation).stdout == "whoami", "handler not wired"
    assert server.handle_passthrough_result(result).stdout == "ack", "no passthrough"
    assert server.timeout == timeout, "timeout was not forwarded"


def test_callback_named_pipe_server_checks_the_platform_before_timeouts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Windows-only guard wins over timeout validation on POSIX."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)

    with pytest.raises(RuntimeError, match="only available on Windows"):
        CallbackNamedPipeServer(
            tmp_path / "ipc.sock",
            _echo,
            _ack,
            timeout=0.0,
            accept_timeout=0.0,
        )
