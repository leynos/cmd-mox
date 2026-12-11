"""Worker request-handling and pipe-creation tests.

These tests drive one client through ``_handle_client`` and assert the
creation specification and the diagnostics for unexpected failures.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ

import pytest

from cmd_mox.ipc import named_pipe
from cmd_mox.ipc.windows import (
    ERROR_BROKEN_PIPE,
    ERROR_NO_DATA,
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
