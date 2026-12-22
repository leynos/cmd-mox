"""Cancellable overlapped-read tests for the named-pipe transport.

These tests cover the chunked read, the pending wait, cancellation and drain
identity, and the bounded worker events each outcome emits.
"""

from __future__ import annotations

import threading
import time
import typing as typ

import pytest

from cmd_mox.ipc import _observability
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc.windows import (
    ERROR_IO_INCOMPLETE,
    ERROR_IO_PENDING,
    ERROR_MORE_DATA,
)
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    UNEXPECTED_WINERROR,
    FakeEventHandle,
    FakeNamedPipeBackend,
    FakeWin32Event,
    FakeWin32File,
    FakeWinError,
    PatchWin32,
    ScriptedRead,
    build_state,
    closed_pipe_handles,
    fake_backend_fixture,
    patch_win32_fixture,
)
from cmd_mox.unittests._named_pipe_test_helpers import (
    _assert_bounded,
    _clocked_wait,
    _connection_events,
    _run_worker,
    _worker_events,
)

# ---------------------------------------------------------------------------
# Message-size bound
# ---------------------------------------------------------------------------


def test_read_chunk_refuses_a_chunk_once_the_budget_is_spent(
    patch_win32: PatchWin32,
) -> None:
    """The connection budget bounds every chunk, not just the first."""
    file_fake, _pipe_fake = patch_win32(FakeWin32File(reads=[ScriptedRead(data=b"hi")]))
    state = build_state()

    with pytest.raises(PipeReadCancelled) as excinfo:
        state._read_chunk(object(), time.monotonic() - 1.0, 8)

    assert excinfo.value.timed_out is True, "a spent budget was not a timeout"
    assert file_fake.read_calls == 0, "an expired budget still issued a read"
    assert not file_fake.cancelled, "nothing was pending to cancel"


def test_read_chunk_waits_for_a_pending_overlapped_read(
    patch_win32: PatchWin32,
) -> None:
    """A pending read is awaited and then collected."""
    event_fake = FakeWin32Event()
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=event_fake,
    )
    state = build_state()

    result = state._read_chunk(object(), time.monotonic() + 5.0, 8)

    assert result == (0, b"hi"), "read result mismatch"
    assert len(event_fake.waits) == 1, "the pending read was not awaited"
    assert not file_fake.cancelled, "a completed read was cancelled"
    assert file_fake.closed, "the overlapped event handle leaked"


def test_read_chunk_runs_the_shared_overlapped_lifecycle(  # ruff: ignore[too-many-locals] - each local names one distinct identity the read must preserve
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read issues, waits, drains, and closes one operation in place.

    The lifecycle now lives in :mod:`cmd_mox.ipc._overlapped_io`, shared with
    the client, so this pins the parts the server depends on: one operation,
    awaited on its own event plus the shutdown handle, and the event released.
    """
    event_fake = FakeWin32Event()
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=event_fake,
    )
    state = build_state()
    handle = object()

    status, data = state._read_chunk(handle, time.monotonic() + 5.0, 8)

    [(read_handle, buffer, overlapped)] = file_fake.read_operations
    operation_event = typ.cast("typ.Any", overlapped).hEvent
    assert status == 0, "the completed read reported pending"
    assert data == b"hi", "the completed read lost its bytes"
    assert read_handle is handle, "the read started on another handle"
    assert bytes(buffer[:2]) == b"hi", "the read filled some other buffer"
    assert (handle, overlapped, True) in file_fake.overlapped_results, (
        "the completed read was not drained"
    )
    [(watched_handles, _all, _ms)] = event_fake.waits
    assert operation_event == watched_handles[0], (
        "the wait did not watch the read's event"
    )
    assert len(watched_handles) == 2, "the wait did not include the shutdown event"
    assert operation_event in file_fake.closed, "the overlapped event leaked"


def test_read_chunk_wait_covers_the_deadline_and_the_stop_handle(
    patch_win32: PatchWin32,
) -> None:
    """The wait watches both the read event and the shutdown event."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=event_fake,
    )
    state = build_state()

    state._read_chunk(object(), time.monotonic() + 5.0, 8)

    handles, wait_all, timeout_ms = event_fake.waits[0]
    assert len(handles) == 2, "the shutdown event was not part of the wait"
    assert handles[1] is state._stop_handle, "the stop handle was not awaited"
    assert wait_all is False, "the wait must return on the first signal"
    assert 0 < timeout_ms <= 5000, "the deadline was not converted to a timeout"


@pytest.mark.parametrize(
    ("wait_result", "timed_out"),
    [
        (FakeWin32Event.WAIT_TIMEOUT, True),
        (FakeWin32Event.WAIT_OBJECT_0 + 1, False),
    ],
    ids=["deadline-expired", "server-stopped"],
)
def test_read_chunk_cancels_and_drains_on_wait_failure(  # ruff: ignore[too-many-locals] - each local names one distinct identity the cancellation must preserve
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    wait_result: int,
    timed_out: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized expectation, not an API flag
) -> None:
    """A deadline or a stop cancels the read in the reading thread itself."""
    event_fake = FakeWin32Event([wait_result])
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=event_fake,
    )
    state = build_state()
    _clocked_wait(state, monkeypatch)
    handle = object()

    with pytest.raises(PipeReadCancelled) as excinfo:
        state._read_chunk(handle, time.monotonic() + 5.0, 8)

    assert excinfo.value.timed_out is timed_out, "cancellation cause mismatch"
    [(_, _buffer, overlapped)] = file_fake.read_operations
    operation_event = typ.cast("typ.Any", overlapped).hEvent
    assert file_fake.cancel_calls == [(handle, overlapped)], (
        "the pending read was not cancelled in place"
    )
    assert file_fake.overlapped_results == [(handle, overlapped, False)], (
        "the cancelled read was not drained before release"
    )
    [(watched_handles, _all, _ms)] = event_fake.waits
    watched_event, stop_handle = watched_handles
    assert watched_event == operation_event, "the wait did not watch the read's event"
    assert operation_event is not stop_handle, "the wait watched one handle twice"
    assert file_fake.closed == [operation_event], "the overlapped event leaked"


def test_the_drain_falls_back_to_a_blocking_wait_after_the_grace() -> None:
    """A poll that never completes escalates to a blocking wait before release.

    Windows requires the OVERLAPPED and buffer to stay valid until the operation
    completes, so once the non-blocking grace expires the drain must wait for
    terminal completion rather than freeing memory the kernel might still touch.
    """
    from cmd_mox.ipc import _overlapped_io

    polls: list[str] = []
    blocks: list[str] = []
    now = [0.0]

    class _Backend:
        """Backend whose non-blocking poll never completes."""

        error = FakeWinError

        def cancel_io(self, _handle: object, _overlapped: object) -> None:
            """Record the cancellation."""

        def poll_overlapped_result(self, _handle: object, _overlapped: object) -> int:
            """Advance the test clock, report the operation still pending."""
            polls.append("poll")
            now[0] += 10.0
            raise FakeWinError(ERROR_IO_INCOMPLETE)

        def get_overlapped_result(self, _handle: object, _overlapped: object) -> int:
            """Report terminal completion from the blocking wait."""
            blocks.append("block")
            return 0

    backend = typ.cast("_overlapped_io.NamedPipeBackend", _Backend())
    in_flight = _overlapped_io._InFlight(object(), object(), object())

    _overlapped_io._cancel_and_drain(backend, in_flight, clock=lambda: now[0])

    assert polls, "the drain never polled before blocking"
    assert blocks == ["block"], "the drain freed the buffer without a blocking wait"


def test_blocked_client_read_times_out_and_cleans_up(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent client is timed out; its worker finishes and frees its permit."""
    file_fake, pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(status=ERROR_IO_PENDING)]),
        win32event=FakeWin32Event([FakeWin32Event.WAIT_TIMEOUT]),
    )
    state = build_state()
    _clocked_wait(state, monkeypatch)
    state._client_slots = threading.BoundedSemaphore(1)
    handle = object()

    with _observability.capture_ipc_events() as events:
        slot = _run_worker(state, handle)

    [timed_out] = _connection_events(events)
    assert (timed_out.outcome, timed_out.error_category) == (
        "receive_timeout",
        "timeout",
    ), "wrong timeout category"
    assert timed_out.message_size is None, "timeout must not report a size"
    [completed] = _worker_events(events, "completed")
    _assert_bounded(completed)
    assert file_fake.cancelled == [handle], "the blocked read was not cancelled"
    assert pipe_fake.disconnected == [handle], "handle was not disconnected"
    assert handle in file_fake.closed, "handle was not closed"
    assert slot.released, "permit was not released"
    assert state._client_slots.acquire(blocking=False), "capacity was not returned"
    assert not state._get_active_threads(), "the worker thread was left running"


def test_shutdown_cancelled_read_is_reported_as_a_stopped_worker(
    patch_win32: PatchWin32,
) -> None:
    """A read cancelled by ``stop`` completes rather than reporting a timeout."""
    patch_win32(
        FakeWin32File(reads=[ScriptedRead(status=ERROR_IO_PENDING)]),
        win32event=FakeWin32Event([FakeWin32Event.WAIT_OBJECT_0 + 1]),
    )
    state = build_state()
    state._client_slots = threading.BoundedSemaphore(1)

    with _observability.capture_ipc_events() as events:
        slot = _run_worker(state, object())

    completed = _worker_events(events, "completed")
    assert len(completed) == 1, "shutdown cancellation was not reported"
    assert completed[0].error_category == "ServerStopped", "wrong category"
    assert not _connection_events(events), "shutdown reported as a connection fate"
    assert slot.released, "permit was not released"


def test_read_chunk_treats_a_more_data_completion_as_a_continuation(
    patch_win32: PatchWin32,
) -> None:
    """``GetOverlappedResult`` raising ``ERROR_MORE_DATA`` continues the message."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(
            reads=[ScriptedRead(data=b"hi", error=FakeWinError(ERROR_MORE_DATA))]
        ),
        win32event=event_fake,
    )
    state = build_state()

    status, data = state._read_chunk(object(), time.monotonic() + 5.0, 2)

    assert status == ERROR_MORE_DATA, "continuation status lost"
    assert data == b"hi", "a filled buffer must be returned in full"
    assert event_fake.waits == [], "a synchronous completion was waited on"


def test_read_chunk_keeps_an_immediate_more_data_status(
    patch_win32: PatchWin32,
) -> None:
    """A synchronous ``ERROR_MORE_DATA`` from ``ReadFile`` is not lost.

    ``GetOverlappedResult`` reports only a byte count for a completed read and
    cannot reproduce the immediate continuation status, so the status must come
    from ``ReadFile`` itself. A reader that saw ``0`` here would stop at a full
    buffer and truncate the message.
    """
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_MORE_DATA)]),
        win32event=event_fake,
    )
    state = build_state()

    status, data = state._read_chunk(object(), time.monotonic() + 5.0, 2)

    assert status == ERROR_MORE_DATA, "the immediate continuation status was lost"
    assert data == b"hi", "a filled buffer must be returned in full"
    assert event_fake.waits == [], "a synchronous completion was waited on"


def test_read_chunk_treats_a_pending_readfile_error_as_a_pending_read(
    patch_win32: PatchWin32,
) -> None:
    """``ReadFile`` raising ``ERROR_IO_PENDING`` still awaits completion."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(
            reads=[ScriptedRead(data=b"hi", start_error=FakeWinError(ERROR_IO_PENDING))]
        ),
        win32event=event_fake,
    )
    state = build_state()

    status, data = state._read_chunk(object(), time.monotonic() + 5.0, 2)

    assert status == 0, "a completed pending read must report success"
    assert data == b"hi", "the awaited read did not deliver its data"
    assert len(event_fake.waits) == 1, "the pending read was not awaited"


def test_read_chunk_propagates_an_unexpected_readfile_error(
    patch_win32: PatchWin32,
) -> None:
    """Any other ``ReadFile`` failure reaches the caller unchanged."""
    patch_win32(
        FakeWin32File(
            reads=[ScriptedRead(start_error=FakeWinError(UNEXPECTED_WINERROR))]
        ),
        win32event=FakeWin32Event(),
    )
    state = build_state()

    with pytest.raises(FakeWinError) as excinfo:
        state._read_chunk(object(), time.monotonic() + 5.0, 2)

    assert excinfo.value.winerror == UNEXPECTED_WINERROR, "wrong error propagated"
