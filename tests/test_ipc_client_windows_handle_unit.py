"""Unit tests for the Windows IPC client's pipe open, mode, and close behaviour.

The client opens the pipe through the injected backend rather than a
module-global ``win32file`` helper, so these tests drive the fake backend the
client is built with and assert the exact open arguments, the message-mode
change, the failure paths, and the handle bookkeeping.
"""

from __future__ import annotations

import pytest

from cmd_mox.ipc.windows import ERROR_IO_PENDING, ERROR_PIPE_BUSY
from cmd_mox.unittests._named_pipe_fakes import (
    FakeEventHandle,
    FakeOverlapped,
    FakeWin32File,
    ScriptedWrite,
)
from tests.helpers.ipc_windows import DummyPipeError, build_fake_backend


def test_open_pipe_uses_exact_win32_open_and_mode_arguments() -> None:
    """The handle is opened read/write, overlapped, then switched to message mode.

    ``FILE_FLAG_OVERLAPPED`` is the load-bearing flag: the client issues every
    blocking call against an ``OVERLAPPED`` structure, so a synchronous handle
    would make the deadline unable to cancel anything.
    """
    handle = object()
    file_fake = FakeWin32File(create_file_result=handle)
    backend = build_fake_backend(win32file=file_fake)

    result = backend.open_pipe(r"\\.\pipe\cmd-mox")

    assert result is handle, "the opened handle was not returned"
    assert file_fake.create_file_calls == [  # pylint: disable=prefer-snapshot-assertion  # the exact Win32 open tuple is the contract under test; a snapshot would hide which field changed
        (
            r"\\.\pipe\cmd-mox",
            FakeWin32File.GENERIC_READ | FakeWin32File.GENERIC_WRITE,
            0,
            None,
            FakeWin32File.OPEN_EXISTING,
            FakeWin32File.FILE_FLAG_OVERLAPPED,
            None,
        )
    ], "CreateFile did not receive the exact Windows open arguments"
    assert backend.pipe.mode_calls == [(handle, 2, None, None)], (
        "the handle was not switched to message mode"
    )


def test_open_pipe_propagates_the_open_failure() -> None:
    """A failed ``CreateFile`` surfaces verbatim and skips mode setting."""
    error = DummyPipeError(ERROR_PIPE_BUSY)
    file_fake = FakeWin32File(create_file_result=error)
    backend = build_fake_backend(win32file=file_fake)

    with pytest.raises(DummyPipeError) as excinfo:
        backend.open_pipe("pipe")

    assert excinfo.value is error, "the pipe error was replaced"
    assert not backend.pipe.mode_calls, "mode setting ran without a handle"


def test_open_pipe_leaves_the_event_handle_independent_of_the_pipe() -> None:
    """The overlapped events and the pipe handle are never the same object.

    A regression that returned the event as the handle would compile and even
    type-check, but every later read would target the wrong object.
    """
    handle = object()
    backend = build_fake_backend(win32file=FakeWin32File(create_file_result=handle))

    pipe_handle = backend.open_pipe("pipe")
    overlapped, event = backend.create_overlapped()

    assert isinstance(event, FakeEventHandle), "the event is not an event handle"
    assert isinstance(overlapped, FakeOverlapped), "the overlapped was not built"
    assert pipe_handle is not event, "the pipe handle was confused with an event"


def test_close_handle_records_each_close_through_the_backend() -> None:
    """Closing through the backend records every call without raising."""
    handle = object()
    file_fake = FakeWin32File(create_file_result=handle)
    backend = build_fake_backend(win32file=file_fake)

    backend.close_handle(handle)
    backend.close_handle(handle)

    assert file_fake.closed == [handle, handle], "the closes were not recorded"


def test_scripted_write_reports_a_pending_status_once() -> None:
    """A scripted pending write reports its status and accepted byte count."""
    file_fake = FakeWin32File(writes=[ScriptedWrite(status=ERROR_IO_PENDING)])
    backend = build_fake_backend(win32file=file_fake)
    handle, overlapped = object(), object()

    status, count = backend.write_file(handle, b"payload", overlapped)

    assert status == ERROR_IO_PENDING, "the pending status was not reported"
    assert count == len(b"payload"), "the accepted byte count changed"
