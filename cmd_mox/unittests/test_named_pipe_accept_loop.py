"""Accept-loop, stop-signalling, and wakeup tests.

These tests drive ``serve_forever`` and the stop path through the scriptable
fakes, including the bounded wakeup open and its diagnostics.
"""

from __future__ import annotations

import logging

import pytest

from cmd_mox.ipc import _observability
from cmd_mox.ipc.windows import (
    ERROR_FILE_NOT_FOUND,
    ERROR_OPERATION_ABORTED,
    ERROR_PIPE_BUSY,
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
from cmd_mox.unittests._named_pipe_test_helpers import _worker_events


@pytest.mark.usefixtures("windows_platform")
def test_serve_forever_spawns_handler_until_stopped(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connected client is handed to a handler thread before shutdown."""
    handle = object()
    file_fake, _pipe_fake = patch_win32(win32pipe=FakeWin32Pipe(handles=[handle]))
    state = build_state()
    spawned: list[object] = []

    def fake_spawn(client_handle: object, _slot: object = None) -> bool:
        """Record the dispatched client, request shutdown, and accept it."""
        spawned.append(client_handle)
        state.stop_event.set()
        return True

    monkeypatch.setattr(state, "_spawn_handler_thread", fake_spawn)

    with _observability.capture_ipc_events() as events:
        state.serve_forever()

    assert spawned == [handle], "the client was not dispatched to a handler"
    assert state.ready_event.is_set(), "readiness was never signalled"
    assert not _worker_events(events, "rejected"), "an admitted client was refused"
    assert closed_pipe_handles(file_fake) == [], "the admitted handle was disposed"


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
    is_logged: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized expectation, not an API flag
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
