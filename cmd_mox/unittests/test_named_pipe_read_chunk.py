"""Cancellable overlapped-read tests for the named-pipe transport.

These tests cover the chunked read, the pending wait, cancellation and drain
identity, and the bounded worker events each outcome emits.
"""

from __future__ import annotations

import threading
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from cmd_mox.ipc import _observability
from cmd_mox.ipc._overlapped_io import OverlappedCancelled
from cmd_mox.ipc.windows import ERROR_IO_PENDING, ERROR_MORE_DATA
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

    with pytest.raises(OverlappedCancelled) as excinfo:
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
    [(watched, _stop)] = [handles for handles, _all, _ms in event_fake.waits]
    watched_handles = typ.cast("cabc.Sequence[object]", watched)
    assert operation_event == watched_handles[0], (
        "the wait did not watch the read's event"
    )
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
    timed_out: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - parametrized expectation, not an API flag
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

    with pytest.raises(OverlappedCancelled) as excinfo:
        state._read_chunk(handle, time.monotonic() + 5.0, 8)

    assert excinfo.value.timed_out is timed_out, "cancellation cause mismatch"
    [(_, _buffer, overlapped)] = file_fake.read_operations
    operation_event = typ.cast("typ.Any", overlapped).hEvent
    assert file_fake.cancel_calls == [(handle, overlapped)], (
        "the pending read was not cancelled in place"
    )
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the cancelled read was not drained before release"
    )
    [(watched, stop_handle)] = [handles for handles, _all, _ms in event_fake.waits]
    assert watched == [operation_event, stop_handle], (
        "the wait did not watch the read's event and the shutdown event"
    )
    assert operation_event is not stop_handle, "the wait watched one handle twice"
    assert file_fake.closed == [operation_event], "the overlapped event leaked"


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

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    timed_out = _worker_events(events, "timeout")
    assert len(timed_out) == 1, "the timeout was not reported"
    assert timed_out[0].error_category == "ReadTimeout", "wrong timeout category"
    assert timed_out[0].message_size is None, "timeout must not report a size"
    _assert_bounded(timed_out[0])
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

    with _observability.capture_events() as events:
        slot = _run_worker(state, object())

    completed = _worker_events(events, "completed")
    assert len(completed) == 1, "shutdown cancellation was not reported"
    assert completed[0].error_category == "ServerStopped", "wrong category"
    assert not _worker_events(events, "timeout"), "shutdown reported as a timeout"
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
