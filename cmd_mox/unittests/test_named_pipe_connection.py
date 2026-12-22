"""Connection establishment and connect-failure mapping tests.

These tests drive ``_try_connect_pipe`` and ``_await_connection`` through the
scriptable Win32 fakes and assert the accept-loop decision plus diagnostics.
"""

from __future__ import annotations

import dataclasses as dc
import logging

import pytest

from cmd_mox.ipc import named_pipe
from cmd_mox.ipc.windows import (
    ERROR_BROKEN_PIPE,
    ERROR_IO_PENDING,
    ERROR_NO_DATA,
    ERROR_OPERATION_ABORTED,
    ERROR_PIPE_CONNECTED,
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
    expect_closed: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized expectation, not an API flag
) -> None:
    """Connection failures map to accept-loop control-flow decisions."""
    file_fake, _pipe_fake = patch_win32(
        win32pipe=FakeWin32Pipe(connect_results=[FakeWinError(winerror)])
    )
    handle = object()

    assert build_state()._try_connect_pipe(handle) == expected, "bad decision"
    expected_closed = [handle] if expect_closed else []
    assert closed_pipe_handles(file_fake) == expected_closed, "handle disposal mismatch"


@dc.dataclass(slots=True, frozen=True)
class _ConnectionErrorCase:
    """One connect failure and its expected decision, disposal, and logging."""

    winerror: int | None
    expected: tuple[bool, bool]
    expect_closed: bool
    expect_logged: bool


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _ConnectionErrorCase(
                winerror=ERROR_PIPE_CONNECTED,
                expected=(True, True),
                expect_closed=False,
                expect_logged=False,
            ),
            id="connected",
        ),
        pytest.param(
            _ConnectionErrorCase(
                winerror=ERROR_OPERATION_ABORTED,
                expected=(False, False),
                expect_closed=True,
                expect_logged=False,
            ),
            id="aborted",
        ),
        pytest.param(
            _ConnectionErrorCase(
                winerror=ERROR_NO_DATA,
                expected=(False, False),
                expect_closed=True,
                expect_logged=False,
            ),
            id="no-data",
        ),
        pytest.param(
            _ConnectionErrorCase(
                winerror=UNEXPECTED_WINERROR,
                expected=(True, False),
                expect_closed=True,
                expect_logged=True,
            ),
            id="unexpected",
        ),
        pytest.param(
            _ConnectionErrorCase(
                winerror=None,
                expected=(True, False),
                expect_closed=True,
                expect_logged=True,
            ),
            id="no-winerror",
        ),
    ],
)
def test_handle_connection_error_reports_the_exact_failure(
    patch_win32: PatchWin32,
    caplog: pytest.LogCaptureFixture,
    case: _ConnectionErrorCase,
) -> None:
    """Each connect failure maps to a decision, a close, and a diagnostic."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()
    exc = FakeWinError(case.winerror)

    assert state._handle_connection_error(exc, handle) == case.expected, "bad decision"

    closed = closed_pipe_handles(file_fake)
    expected_closed = [handle] if case.expect_closed else []
    assert closed == expected_closed, "handle disposal mismatch"
    if case.expect_logged:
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
        pytest.param(ERROR_BROKEN_PIPE, True, id="broken-pipe"),
        pytest.param(ERROR_NO_DATA, True, id="no-data"),
        pytest.param(UNEXPECTED_WINERROR, False, id="unexpected"),
        pytest.param(None, False, id="no-winerror"),
    ],
)
def test_peer_close_detection_maps_every_error_code(
    winerror: int | None, *, expected: bool
) -> None:
    """Only the two disconnect codes count as the peer closing the pipe."""
    assert named_pipe.serving.is_peer_close(FakeWinError(winerror)) is expected, (
        f"winerror {winerror} should map to peer_close={expected}"
    )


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
