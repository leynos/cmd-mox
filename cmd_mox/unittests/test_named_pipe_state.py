"""Cross-platform unit tests for the Windows named-pipe transport.

The transport only runs on Windows, so these tests substitute fakes for the
``pywin32`` modules and force :data:`cmd_mox._path_utils.IS_WINDOWS` to ``True``
where the production code branches on the platform.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import pathlib
import threading
import time
import typing as typ

import pytest

from cmd_mox.domain import Invocation, PassthroughResult, Response
from cmd_mox.ipc import named_pipe
from cmd_mox.ipc._named_pipe_limits import join_threads_before
from cmd_mox.ipc.named_pipe import (
    CallbackNamedPipeServer,
    NamedPipeServer,
)
from cmd_mox.ipc.windows import (
    ERROR_BROKEN_PIPE,
    ERROR_FILE_NOT_FOUND,
    ERROR_IO_PENDING,
    ERROR_NO_DATA,
    ERROR_OPERATION_ABORTED,
    ERROR_PIPE_BUSY,
    ERROR_PIPE_CONNECTED,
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
from cmd_mox.unittests.test_ipc_deadline import _FakeClock


def _finished_thread() -> threading.Thread:
    """Return a thread that has already run to completion.

    Returns
    -------
    threading.Thread
        A started and joined thread.
    """
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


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


def test_named_pipe_server_requires_windows(tmp_path: pathlib.Path) -> None:
    """Constructing the server on POSIX should fail fast."""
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


@pytest.mark.usefixtures("windows_platform")
@pytest.mark.parametrize(
    ("results", "startup_failed", "expected_reason"),
    [
        pytest.param([True], False, None, id="ready"),
        pytest.param(
            [True],
            True,
            "failed to create its first pipe instance",
            id="creation-failed",
        ),
        pytest.param(
            [False],
            False,
            "not accepting connections within timeout",
            id="timed-out",
        ),
    ],
)
def test_wait_until_ready_uses_one_bounded_wait(
    tmp_path: pathlib.Path,
    patch_win32: PatchWin32,
    results: list[bool],
    startup_failed: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
    expected_reason: str | None,
) -> None:
    """Readiness waits once for the configured timeout and reports the cause."""
    patch_win32(FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND)))
    server = NamedPipeServer(tmp_path / "ipc.sock", timeout=0.75)
    state = build_state()
    ready = _ReadyEventDouble(results)
    state.ready_event = typ.cast("threading.Event", ready)
    state.startup_failed = startup_failed
    server._server = state

    if expected_reason is None:
        assert server._wait_until_ready() is None, "a ready state should not raise"
        assert not state.stop_event.is_set(), "a ready server was stopped"
    else:
        with pytest.raises(RuntimeError) as excinfo:
            server._wait_until_ready()
        expected = f"Named pipe {server._pipe_name} {expected_reason}"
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
    monkeypatch.setattr("cmd_mox.ipc.named_pipe.path_utils.IS_WINDOWS", False)

    with pytest.raises(RuntimeError, match="only available on Windows"):
        CallbackNamedPipeServer(
            tmp_path / "ipc.sock",
            _echo,
            _ack,
            timeout=0.0,
            accept_timeout=0.0,
        )


def test_try_connect_pipe_reports_success(patch_win32: PatchWin32) -> None:
    """A successful connection keeps serving with a connected handle."""
    _file_fake, pipe_fake = patch_win32()
    handle = object()

    assert build_state()._try_connect_pipe(handle) == (True, True), "bad decision"
    assert pipe_fake.connect_calls == [handle], "handle was not connected"


@pytest.mark.parametrize(
    ("winerror", "expected", "expect_closed"),
    [
        (ERROR_PIPE_CONNECTED, (True, True), False),
        (ERROR_OPERATION_ABORTED, (False, False), True),
        (ERROR_NO_DATA, (False, False), True),
        (UNEXPECTED_WINERROR, (True, False), True),
        (None, (True, False), True),
    ],
    ids=["already-connected", "aborted", "no-data", "unexpected", "no-winerror"],
)
def test_try_connect_pipe_maps_errors(
    patch_win32: PatchWin32,
    winerror: int | None,
    expected: tuple[bool, bool],
    expect_closed: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
) -> None:
    """Connection failures map to accept-loop control-flow decisions."""
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[FakeWinError(winerror)])
    )
    handle = object()

    assert build_state()._try_connect_pipe(handle) == expected, "bad decision"
    closed = closed_pipe_handles(file_fake)
    assert (closed == [handle]) is expect_closed, "handle disposal mismatch"


@pytest.mark.parametrize(
    ("winerror", "expected", "expect_closed", "expect_logged"),
    [
        pytest.param(ERROR_PIPE_CONNECTED, (True, True), False, False, id="connected"),
        pytest.param(
            ERROR_OPERATION_ABORTED, (False, False), True, False, id="aborted"
        ),
        pytest.param(ERROR_NO_DATA, (False, False), True, False, id="no-data"),
        pytest.param(UNEXPECTED_WINERROR, (True, False), True, True, id="unexpected"),
        pytest.param(None, (True, False), True, True, id="no-winerror"),
    ],
)
def test_handle_connection_error_reports_the_exact_failure(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
    winerror: int | None,
    expected: tuple[bool, bool],
    expect_closed: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
    expect_logged: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
) -> None:
    """Each connect failure maps to a decision, a close, and a diagnostic."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()
    exc = FakeWinError(winerror)

    assert state._handle_connection_error(exc, handle) == expected, "bad decision"

    closed = closed_pipe_handles(file_fake)
    assert (closed == [handle]) is expect_closed, "handle disposal mismatch"
    if expect_logged:
        [record] = caplog.records
        assert record.levelno == logging.ERROR, "the failure was not logged as an error"
        assert record.getMessage() == "Named pipe connect failed", "message changed"
        assert record.exc_info is not None, "the exception context was dropped"
        assert record.exc_info[1] is exc, "the original exception was not attached"
    else:
        assert caplog.records == [], "an expected failure was logged"


@pytest.mark.parametrize(
    ("winerror", "expected"),
    [
        pytest.param(ERROR_BROKEN_PIPE, "BrokenPipe", id="broken-pipe"),
        pytest.param(ERROR_NO_DATA, "NoData", id="no-data"),
        pytest.param(UNEXPECTED_WINERROR, "PipeError", id="unexpected"),
        pytest.param(None, "PipeError", id="no-winerror"),
    ],
)
def test_pipe_error_category_maps_every_error_code(
    winerror: int | None, expected: str
) -> None:
    """Error codes map to the closed set of failure labels."""
    assert build_state()._pipe_error_category(FakeWinError(winerror)) == expected


def test_try_connect_pipe_awaits_a_pending_connection(
    patch_win32: PatchWin32,
) -> None:
    """A pending ``ConnectNamedPipe`` is awaited before serving the client."""
    event_fake = FakeWin32Event()
    file_fake, pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=event_fake,
    )
    handle = object()

    assert build_state()._try_connect_pipe(handle) == (True, True), "bad decision"

    [(connected_handle, overlapped)] = pipe_fake.connect_overlapped
    assert connected_handle is handle, "the connect was issued on another handle"
    event = event_fake.events[0]
    [(handles, wait_all, _wait_ms)] = event_fake.waits
    assert handles[0] is event, "the connect event was not awaited"
    assert wait_all is False, "the connect wait must return on the first signal"
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the completed connect was not drained on its own handle"
    )
    assert file_fake.closed == [event], "the connect event leaked"
    assert file_fake.cancelled == [], "a completed connect was cancelled"
    assert closed_pipe_handles(file_fake) == [], "the client handle was closed"


def test_try_connect_pipe_reuses_the_pending_connect_after_a_poll_expiry(
    patch_win32: PatchWin32,
) -> None:
    """An expired accept slice re-waits on the same pending connect."""
    event_fake = FakeWin32Event([FakeWin32Event.WAIT_TIMEOUT])
    file_fake, pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=event_fake,
    )
    handle = object()

    assert build_state(accept_timeout=0.25)._try_connect_pipe(handle) == (
        True,
        True,
    ), "the accept loop stopped after one expired slice"

    assert pipe_fake.connect_calls == [handle], "the pending connect was re-issued"
    assert [wait[2] for wait in event_fake.waits] == [250, 250], (
        "each slice did not use the accept interval"
    )
    assert not file_fake.cancelled, "an expired slice cancelled the connect"
    assert closed_pipe_handles(file_fake) == [], "the handle was closed early"


def test_try_connect_pipe_stops_after_a_poll_expiry_when_stopping(
    patch_win32: PatchWin32,
) -> None:
    """A slice that expires while stopping cancels the pending connect."""
    event_fake = FakeWin32Event([FakeWin32Event.WAIT_TIMEOUT])
    file_fake, pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=event_fake,
    )
    state = build_state()
    state.stop_event.set()
    handle = object()

    assert state._try_connect_pipe(handle) == (False, False), "bad decision"

    [(_, overlapped)] = pipe_fake.connect_overlapped
    assert file_fake.cancel_calls == [(handle, overlapped)], (
        "the pending connect was not cancelled in place"
    )
    assert event_fake.waits[0][0][0] is event_fake.events[0], (
        "the connect wait did not watch its own event"
    )
    assert closed_pipe_handles(file_fake) == [handle], "handle was not closed"


def test_try_connect_pipe_stops_when_shutdown_wins_the_race(
    patch_win32: PatchWin32,
) -> None:
    """A shutdown during accept cancels the connect and ends the loop."""
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=FakeWin32Event([FakeWin32Event.WAIT_OBJECT_0 + 1]),
    )
    handle = object()

    assert build_state()._try_connect_pipe(handle) == (False, False), "bad decision"
    assert file_fake.cancelled == [handle], "the pending connect was not cancelled"
    assert closed_pipe_handles(file_fake) == [handle], "handle was not closed"


def test_try_connect_pipe_maps_a_failed_overlapped_connect(
    patch_win32: PatchWin32,
) -> None:
    """A connect that fails on completion is mapped like a direct failure."""
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[]),
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=FakeWin32Event(),
    )
    state = build_state()
    handle = object()

    def fail_result(*_args: object) -> int:
        """Raise a fake Win32 error as the overlapped result of the connect."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    file_fake.GetOverlappedResult = fail_result  # type: ignore[method-assign, ty:invalid-assignment]

    assert state._try_connect_pipe(handle) == (True, False), "bad decision"
    assert closed_pipe_handles(file_fake) == [handle], "handle was not closed"


def test_try_connect_pipe_treats_a_connected_completion_as_success(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pending connect that reports the client attached is already usable."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    event_fake = FakeWin32Event()
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[ERROR_IO_PENDING]),
        win32event=event_fake,
    )
    state = build_state()
    handle = object()

    def fail_result(*_args: object) -> int:
        """Report the already-connected status when the connect completes."""
        raise FakeWinError(ERROR_PIPE_CONNECTED)

    file_fake.GetOverlappedResult = fail_result  # type: ignore[method-assign, ty:invalid-assignment]

    assert state._try_connect_pipe(handle) == (True, True), "bad decision"
    assert caplog.records == [], "an already-connected client was logged"
    assert file_fake.closed == [event_fake.events[0]], "the connect event leaked"
    assert closed_pipe_handles(file_fake) == [], "a connected handle was closed"


def test_dispose_handle_closes_through_the_injected_backend(
    patch_win32: PatchWin32,
) -> None:
    """Disposing of a client handle calls straight through to its backend."""
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()

    state._dispose_handle(handle)

    assert file_fake.closed == [handle], "handle was not closed"
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle) for call in trace] == [
        ("disconnect", handle),
        ("close", handle),
    ], "the client was closed before it was disconnected"


def test_cancel_overlapped_cancels_and_drains_the_same_operation(
    patch_win32: PatchWin32,
) -> None:
    """Cancellation and the drain identify one handle and one operation."""
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()
    overlapped = object()

    state._cancel_overlapped(handle, overlapped)

    assert file_fake.cancel_calls == [(handle, overlapped)], "cancel lost identity"
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the drain did not wait on the cancelled operation"
    )
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle, call.overlapped) for call in trace] == [
        ("cancel", handle, overlapped),
        ("drain", handle, overlapped),
    ], "cancellation and its drain did not identify one operation"


def test_cancel_overlapped_suppresses_cancel_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing cancellation request still drains the pending operation."""
    file_fake, _pipe_fake = patch_win32()

    def fail_cancel(_handle: object, _overlapped: object) -> None:
        """Raise a backend error from the cancellation request."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "CancelIoEx", fail_cancel)
    state = build_state()
    handle = object()
    overlapped = object()

    state._cancel_overlapped(handle, overlapped)

    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the drain was skipped after a cancellation error"
    )


def test_cancel_overlapped_suppresses_drain_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing drain does not escape the cancelling thread."""
    file_fake, _pipe_fake = patch_win32()

    def fail_drain(
        _handle: object,
        _overlapped: object,
        _wait: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - mirrors pywin32's positional wait flag
    ) -> int:
        """Raise a backend error from the drain."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "GetOverlappedResult", fail_drain)

    build_state()._cancel_overlapped(object(), object())


def test_dispose_handle_suppresses_close_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing close must not escape a worker thread."""
    file_fake, _pipe_fake = patch_win32()

    def fail_close(_handle: object) -> None:
        """Raise a backend error from the close."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "CloseHandle", fail_close)
    handle = object()

    build_state()._dispose_handle(handle)


def test_spawn_handler_thread_tracks_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spawned handler threads are tracked while they run."""
    state = build_state()
    seen: list[object] = []
    started = threading.Event()

    def handler(handle: object, _slot: object = None) -> None:
        """Record the handle and signal that the handler thread has run."""
        seen.append(handle)
        started.set()

    monkeypatch.setattr(state, "_handle_client", handler)
    handle = object()
    state._spawn_handler_thread(handle)

    assert started.wait(2.0), "handler thread never ran"
    assert seen == [handle], "handler received the wrong handle"
    assert len(state._get_active_threads()) == 1, "thread was not tracked"


def test_get_active_threads_returns_a_snapshot() -> None:
    """The active-thread accessor returns a copy of the tracked set."""
    state = build_state()
    thread = _finished_thread()
    state._client_threads.add(thread)

    snapshot = state._get_active_threads()
    snapshot.clear()

    assert state._get_active_threads() == [thread], "snapshot aliased internal state"


def test_state_initialises_its_clock_flags_and_lazy_stop_event(
    fake_backend: FakeNamedPipeBackend,
) -> None:
    """Construction installs the live clock and no Win32 stop handle yet."""
    state = build_state()

    assert state._clock is time.monotonic, "the deadline clock was not installed"
    assert state.startup_failed is False, "the startup flag must start false"

    handle = state._win32_stop_handle()

    assert isinstance(handle, FakeEventHandle), "no Win32 stop event was created"
    assert state._win32_stop_handle() is handle, "the stop event was recreated"
    assert fake_backend.event.events == [handle], "the backend created another event"
    [spec] = fake_backend.event.create_calls
    assert spec == (None, True, False, None), (
        "the stop event must be unnamed, manual-reset, and initially clear"
    )


@pytest.mark.parametrize(
    ("offset", "thread_count", "expected"),
    [(5.0, 0, True), (5.0, 1, True), (5.0, 2, True), (-1.0, 1, False)],
    ids=["no-threads", "one-joined", "all-joined", "deadline-passed"],
)
def test_join_threads_before(
    offset: float,
    thread_count: int,
    expected: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
) -> None:
    """All threads are joined unless the deadline expires part-way."""
    clock = _FakeClock(now=0.0)
    threads = [_finished_thread() for _ in range(thread_count)]

    result = join_threads_before(threads, clock() + offset, clock=clock)

    assert result is expected, "join completion decision mismatch"


def test_join_threads_before_expires_part_way_through_a_sweep() -> None:
    """A deadline spent by an earlier join abandons the remaining threads."""
    clock = _FakeClock(now=0.0)
    first = _finished_thread()
    second = _finished_thread()
    first_timeouts: list[float] = []

    def join_first(timeout: float) -> None:
        """Record the first budget and spend the whole deadline."""
        first_timeouts.append(timeout)
        clock.now = 5.0

    def join_second(_timeout: float) -> None:
        """Fail the test if the expired sweep joins another thread."""
        pytest.fail("joined a thread after the deadline expired")

    first.join = join_first  # type: ignore[method-assign, ty:invalid-assignment]
    second.join = join_second  # type: ignore[method-assign, ty:invalid-assignment]

    result = join_threads_before([first, second], 5.0, clock=clock)

    assert result is False, "the sweep continued past its deadline"
    assert first_timeouts == [5.0], "the first join did not receive the budget"


def test_join_clients_returns_without_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joining clients returns immediately when none are tracked."""
    state = build_state()
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let an extra sweep run with no clients."""
        calls.append(len(calls))
        assert len(calls) <= 2, "join_clients kept sweeping with no clients"
        return []

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    assert state.join_clients(5.0) is None, "join should return promptly"
    assert len(calls) == 1, "join_clients took more than one snapshot"


def test_join_clients_returns_when_deadline_already_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-positive timeout abandons the join without waiting."""
    state = build_state()
    state._client_threads.add(_finished_thread())
    real_snapshot = state._get_active_threads
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let the expired sweep run again."""
        calls.append(len(calls))
        assert len(calls) <= 2, "join_clients did not abandon the expired sweep"
        return real_snapshot()

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    assert state.join_clients(0.0) is None, "join should abandon on expiry"
    assert len(calls) == 1, "join_clients took more than one snapshot"
    assert real_snapshot(), "tracked threads should remain"


def test_join_clients_gives_up_when_a_thread_outlives_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow client thread exhausts the budget and the join is abandoned."""
    state = build_state()
    release = threading.Event()
    # Two blocked threads guarantee the first join exhausts the whole budget,
    # so the second join is abandoned rather than merely timing out.
    blockers = [threading.Thread(target=release.wait, daemon=True) for _ in range(2)]
    for blocker in blockers:
        blocker.start()
    state._client_threads.update(blockers)
    real_snapshot = state._get_active_threads
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let the sweep continue past its deadline."""
        calls.append(len(calls))
        assert len(calls) <= 3, "join_clients kept sweeping after the deadline"
        return real_snapshot()

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    try:
        state.join_clients(0.05)
    finally:
        release.set()
        for blocker in blockers:
            blocker.join(5.0)

    assert len(calls) == 1, "join_clients took more than one snapshot"
    assert len(real_snapshot()) == 2, "threads should remain tracked"


def test_join_clients_waits_for_threads_to_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The join loop exits once handler threads deregister themselves."""
    state = build_state()

    def handler(_handle: object, _slot: object = None) -> None:
        """Deregister the current thread so join_clients sees it finish."""
        with state._client_lock:
            state._client_threads.discard(threading.current_thread())

    monkeypatch.setattr(state, "_handle_client", handler)
    state._spawn_handler_thread(object())

    state.join_clients(5.0)

    assert not state._get_active_threads(), "client threads were not drained"


def test_join_clients_bounds_each_sweep_with_the_state_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every join uses the remaining budget, and the sweep stops at expiry."""
    state = build_state()
    clock = _FakeClock(now=0.0)
    state._clock = clock
    first = _finished_thread()
    second = _finished_thread()
    first_joins: list[float] = []
    second_joins: list[float] = []

    def join_first(timeout: float) -> None:
        """Record the first thread's budget and spend three seconds."""
        first_joins.append(timeout)
        clock.now += 3.0

    def join_second(timeout: float) -> None:
        """Record the second thread's budget and spend four seconds."""
        second_joins.append(timeout)
        clock.now += 4.0

    first.join = join_first  # type: ignore[method-assign, ty:invalid-assignment]
    second.join = join_second  # type: ignore[method-assign, ty:invalid-assignment]
    snapshots = [[first, second], [first], [first]]
    calls: list[int] = []

    def active_threads() -> list[threading.Thread]:
        """Return the next scripted snapshot, failing past the last one."""
        calls.append(len(calls))
        assert len(calls) <= len(snapshots), "join_clients ignored the deadline"
        return snapshots[len(calls) - 1]

    monkeypatch.setattr(state, "_get_active_threads", active_threads)

    state.join_clients(10.0)

    assert first_joins == [10.0, 3.0], "the first thread's budgets were wrong"
    assert second_joins == [7.0], "the second thread's budget was wrong"
    assert len(calls) == 3, "the sweep did not stop after the deadline"


@pytest.mark.usefixtures("windows_platform")
def test_serve_forever_spawns_handler_until_stopped(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connected client is handed to a handler thread before shutdown."""
    handle = object()
    patch_win32(win32pipe=FakeWin32Pipe(handles=[handle]))
    state = build_state()
    spawned: list[object] = []

    def fake_spawn(client_handle: object, _slot: object = None) -> None:
        """Record the dispatched client and request shutdown."""
        spawned.append(client_handle)
        state.stop_event.set()

    monkeypatch.setattr(state, "_spawn_handler_thread", fake_spawn)
    state.serve_forever()

    assert spawned == [handle], "the client was not dispatched to a handler"
    assert state.ready_event.is_set(), "readiness was never signalled"


@pytest.mark.usefixtures("windows_platform")
def test_serve_forever_closes_handle_when_stopped_after_connect(
    patch_win32: PatchWin32,
) -> None:
    """A shutdown racing the connection closes the freshly accepted handle."""
    handle = object()
    state = build_state()
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(
            handles=[handle], connect_results=[state.stop_event.set]
        )
    )

    state.serve_forever()

    assert closed_pipe_handles(file_fake) == [handle], "accepted handle not closed"


@pytest.mark.usefixtures("windows_platform")
def test_serve_forever_stops_when_connect_is_aborted(
    patch_win32: PatchWin32,
) -> None:
    """An aborted connection ends the accept loop."""
    handle = object()
    file_fake, pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(
            handles=[handle],
            connect_results=[FakeWinError(ERROR_OPERATION_ABORTED)],
        )
    )
    state = build_state()

    state.serve_forever()

    assert closed_pipe_handles(file_fake) == [handle], "aborted handle not closed"
    assert len(pipe_fake.create_calls) == 1, "the loop should not accept again"


@pytest.mark.usefixtures("windows_platform")
def test_serve_forever_continues_after_unexpected_connect_error(
    patch_win32: PatchWin32, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected connect error is logged and the loop accepts again."""
    caplog.set_level("ERROR", logger="cmd_mox.ipc.named_pipe")
    _file_fake, pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(
            handles=[object(), FakeWinError(UNEXPECTED_WINERROR)],
            connect_results=[FakeWinError(UNEXPECTED_WINERROR)],
        )
    )
    state = build_state()

    state.serve_forever()

    assert len(pipe_fake.create_calls) == 2, "the loop did not retry the accept"
    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["Named pipe connect failed", "Named pipe accept failed"], (
        "the serve failures were not reported exactly once each"
    )
    assert all(record.exc_info is not None for record in caplog.records), (
        "a serve failure lost its exception context"
    )
    assert all(record.levelno == logging.ERROR for record in caplog.records), (
        "a serve failure was logged below ERROR"
    )


def test_stop_is_idempotent(patch_win32: PatchWin32) -> None:
    """Repeated stop requests poke the pipe only once."""
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND))
    )
    state = build_state()

    state.stop()
    state.stop()

    assert len(file_fake.create_file_calls) == 1, "the pipe was poked twice"
    assert state.ready_event.is_set(), "waiters were not released"


def test_stop_signals_an_existing_win32_stop_handle(patch_win32: PatchWin32) -> None:
    """A shutdown wakes threads already waiting on the Win32 event."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND)),
        win32event=event_fake,
    )
    state = build_state()
    handle = state._win32_stop_handle()

    state.stop()

    assert event_fake.signalled == [handle], "the stop handle was not signalled"


def test_win32_stop_handle_is_presignalled_after_stop(
    patch_win32: PatchWin32,
) -> None:
    """A handle created after ``stop`` starts out signalled."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(FakeWinError(ERROR_FILE_NOT_FOUND)),
        win32event=event_fake,
    )
    state = build_state()
    state.stop()

    handle = state._win32_stop_handle()

    assert event_fake.signalled == [handle], "a late handle missed the wakeup"


def test_poke_pipe_closes_the_wakeup_handle(patch_win32: PatchWin32) -> None:
    """A successful wakeup connection is closed immediately."""
    handle = object()
    file_fake, _pipe_fake = patch_win32(FakeWin32File(handle))

    build_state()._poke_pipe()

    assert file_fake.closed == [handle], "the wakeup handle leaked"


@pytest.mark.parametrize(
    ("winerror", "is_logged"),
    [
        (ERROR_FILE_NOT_FOUND, False),
        (ERROR_PIPE_BUSY, False),
        (UNEXPECTED_WINERROR, True),
    ],
    ids=["not-found", "busy", "unexpected"],
)
def test_poke_pipe_handles_connection_errors(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
    is_logged: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
) -> None:
    """Expected wakeup failures stay silent; unexpected ones are logged."""
    caplog.set_level("DEBUG", logger="cmd_mox.ipc.named_pipe")
    file_fake, _pipe_fake = patch_win32(FakeWin32File(FakeWinError(winerror)))

    build_state()._poke_pipe()

    assert ("wakeup failed" in caplog.text) is is_logged, "logging mismatch"
    assert not file_fake.closed, "no handle exists to close"


def test_poke_pipe_opens_the_documented_wakeup_spec(
    patch_win32: PatchWin32,
) -> None:
    """The wakeup opens the pipe for duplex access with no sharing."""
    handle = object()
    file_fake, _pipe_fake = patch_win32(FakeWin32File(handle))

    build_state()._poke_pipe()

    expected = (
        "pipe",
        FakeWin32File.GENERIC_READ | FakeWin32File.GENERIC_WRITE,
        0,
        None,
        FakeWin32File.OPEN_EXISTING,
        0,
        None,
    )
    assert file_fake.create_file_calls == [expected], "the wakeup spec changed"
    assert file_fake.closed == [handle], "the wakeup handle leaked"


def test_poke_pipe_logs_an_unexpected_failure_exactly(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected wakeup failure is reported at debug with its exception."""
    caplog.set_level(logging.DEBUG, logger="cmd_mox.ipc.named_pipe")
    exc = FakeWinError(UNEXPECTED_WINERROR)
    patch_win32(FakeWin32File(exc))

    build_state()._poke_pipe()

    [record] = caplog.records
    assert record.levelno == logging.DEBUG, "the wakeup failure level changed"
    assert record.getMessage() == f"Named pipe wakeup failed: {exc}", (
        "the wakeup diagnostic changed"
    )


@pytest.mark.parametrize("winerror", [ERROR_PIPE_BUSY, ERROR_FILE_NOT_FOUND])
def test_poke_pipe_keeps_expected_failures_silent(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
) -> None:
    """A busy or missing pipe is an expected wakeup failure."""
    caplog.set_level(logging.DEBUG, logger="cmd_mox.ipc.named_pipe")
    patch_win32(FakeWin32File(FakeWinError(winerror)))

    build_state()._poke_pipe()

    assert caplog.records == [], "an expected wakeup failure was logged"


def test_poke_pipe_propagates_non_backend_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only backend errors are handled; anything else reaches the caller."""
    file_fake, _pipe_fake = patch_win32()

    def fail_open(*_args: object) -> object:
        """Raise a non-backend error from the wakeup open."""
        msg = "unexpected open failure"
        raise OSError(msg)

    monkeypatch.setattr(file_fake, "CreateFile", fail_open)

    with pytest.raises(OSError, match="unexpected open failure"):
        build_state()._poke_pipe()


@dc.dataclass(slots=True, frozen=True)
class _HandleClientFailureCase:
    """Windows error and logging expectation for one client failure."""

    winerror: int
    is_logged: bool


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _HandleClientFailureCase(ERROR_BROKEN_PIPE, is_logged=False),
            id="broken-pipe",
        ),
        pytest.param(
            _HandleClientFailureCase(ERROR_NO_DATA, is_logged=False),
            id="no-data",
        ),
        pytest.param(
            _HandleClientFailureCase(UNEXPECTED_WINERROR, is_logged=True),
            id="unexpected",
        ),
    ],
)
def test_handle_client_reports_unexpected_failures(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: _HandleClientFailureCase,
) -> None:
    """Disconnect-style read failures stay quiet; others are logged."""
    caplog.set_level("ERROR", logger="cmd_mox.ipc.named_pipe")
    file_fake, pipe_fake = patch_win32()
    state = build_state()

    def fail_read(_handle: object, _deadline: float) -> bytes:
        """Raise a fake Win32 read error carrying the case's error code."""
        raise FakeWinError(case.winerror)

    monkeypatch.setattr(state, "_read_request", fail_read)
    handle = object()
    state._handle_client(handle)

    assert ("handler failed" in caplog.text) is case.is_logged, "logging mismatch"
    assert file_fake.closed == [handle], "the client handle was not closed"
    assert pipe_fake.disconnected == [handle], "the client was not disconnected"


def test_handle_client_returns_when_request_is_missing(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing request short-circuits before the pipeline runs."""
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: None)
    handle = object()
    state._client_threads.add(threading.current_thread())

    state._handle_client(handle)

    assert file_fake.closed == [handle], "the client handle was not closed"
    assert not state._get_active_threads(), "the client thread was not untracked"


def test_handle_client_suppresses_disconnect_failures(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing disconnect still leaves the handle closed."""
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(disconnect_error=FakeWinError(UNEXPECTED_WINERROR))
    )
    state = build_state()
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: None)
    handle = object()

    state._handle_client(handle)

    assert file_fake.closed == [handle], "the client handle was not closed"
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle) for call in trace] == [
        ("disconnect", handle),
        ("close", handle),
    ], "a failing disconnect skipped or reordered the close"


@pytest.mark.parametrize(
    ("accept_timeout", "expected_ms"),
    [(0.25, 250), (2.0, 2000), (0.0001, 1)],
    ids=["sub-second", "multi-second", "rounds-up-to-one"],
)
def test_create_pipe_instance_forwards_configuration(
    patch_win32: PatchWin32, accept_timeout: float, expected_ms: int
) -> None:
    """Pipe creation passes the derived name, modes, and timeout."""
    handle = object()
    _file_fake, pipe_fake = patch_win32(win32pipe=FakeWin32Pipe(handles=[handle]))
    state = build_state(accept_timeout=accept_timeout)

    created = state._create_pipe_instance()

    [spec] = pipe_fake.create_specs
    assert created is handle, "the created handle was not returned"
    assert spec.name == "pipe", "the pipe name was not forwarded"
    assert spec.open_mode == (
        FakeWin32Pipe.PIPE_ACCESS_DUPLEX | FakeWin32File.FILE_FLAG_OVERLAPPED
    ), "wrong access mode"
    assert spec.pipe_mode == (
        FakeWin32Pipe.PIPE_TYPE_MESSAGE
        | FakeWin32Pipe.PIPE_READMODE_MESSAGE
        | FakeWin32Pipe.PIPE_WAIT
    ), "wrong pipe mode"
    assert spec.max_instances == FakeWin32Pipe.PIPE_UNLIMITED_INSTANCES, (
        "instances were bounded"
    )
    assert spec.out_buffer_size == named_pipe.PIPE_CHUNK_SIZE, "wrong out buffer"
    assert spec.in_buffer_size == named_pipe.PIPE_CHUNK_SIZE, "wrong in buffer"
    assert spec.default_timeout == expected_ms, "the accept timeout was not converted"
    assert spec.security_attributes is None, "security attributes were supplied"
