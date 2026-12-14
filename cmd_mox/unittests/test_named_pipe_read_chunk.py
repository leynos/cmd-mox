"""Cancellable overlapped-read tests for the named-pipe transport.

These tests cover the chunked read, the pending wait, cancellation and drain
identity, and the bounded worker events each outcome emits.
"""

from __future__ import annotations

import threading
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

import pytest

from cmd_mox.ipc import _observability, named_pipe
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc.windows import ERROR_IO_PENDING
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


def test_read_chunk_threads_one_operation_through_its_helpers(  # ruff: ignore[too-many-locals] - each local is an identity the read must preserve
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start, wait, and finish helpers receive one operation's identity."""
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)])
    )
    state = build_state()
    handle = object()
    deadline = time.monotonic() + 5.0
    created: list[tuple[object, object]] = []
    real_create = state._backend.create_overlapped

    def create() -> tuple[object, object]:
        """Record the operation and its event as the transport creates them."""
        pair = real_create()
        created.append(pair)
        return pair

    monkeypatch.setattr(state._backend, "create_overlapped", create)
    helper_names = (
        "_start_overlapped_read",
        "_await_read",
        "_finish_overlapped_read",
    )
    originals = {name: getattr(state, name) for name in helper_names}
    calls: list[tuple[object, ...]] = []

    for name in helper_names:

        def spy(
            *args: object,
            _name: str = name,
            _original: cabc.Callable[..., object] = originals[name],
        ) -> object:
            """Record the helper call, then run the real helper."""
            calls.append((_name, *args))
            return _original(*args)

        monkeypatch.setattr(state, name, spy)

    status, data = state._read_chunk(handle, deadline, 8)

    [(overlapped, event)] = created
    start = next(call for call in calls if call[0] == "_start_overlapped_read")
    awaited = next(call for call in calls if call[0] == "_await_read")
    finish = next(call for call in calls if call[0] == "_finish_overlapped_read")
    buffer = start[2]
    assert status == 0, "the completed read reported pending"
    assert data == b"hi", "the completed read lost its bytes"
    assert start[1] is handle, "the read started on another handle"
    assert start[3] is overlapped, "the read started on another operation"
    assert awaited[1] is handle, "the wait used another handle"
    assert awaited[2] is overlapped, "the wait used another operation"
    assert awaited[3] is event, "the wait used another event"
    assert finish[1] is handle, "completion used another handle"
    assert finish[2] is overlapped, "completion used another operation"
    assert finish[3] is buffer, "completion used another buffer"
    assert finish[4] == 8, "completion lost the chunk size"
    assert file_fake.read_operations == [(handle, buffer, overlapped)], (
        "the backend read did not receive the operation's buffer"
    )
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the backend completed another operation"
    )
    assert file_fake.closed == [event], "the operation's event leaked"
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle) for call in trace] == [
        ("drain", handle),
        ("close", event),
    ], "the operation was not drained before its event was released"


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
def test_read_chunk_cancels_and_drains_on_wait_failure(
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

    with pytest.raises(PipeReadCancelled) as excinfo:
        state._read_chunk(handle, time.monotonic() + 5.0, 8)

    assert excinfo.value.timed_out is timed_out, "cancellation cause mismatch"
    operation_event = event_fake.events[0]
    [(_, _buffer, overlapped)] = file_fake.read_operations
    assert file_fake.cancel_calls == [(handle, overlapped)], (
        "the pending read was not cancelled in place"
    )
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the cancelled read was not drained before release"
    )
    assert event_fake.waits[0][0][0] is operation_event, (
        "the wait did not watch the read's own event"
    )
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
            reads=[
                ScriptedRead(data=b"hi", error=FakeWinError(named_pipe.ERROR_MORE_DATA))
            ]
        ),
        win32event=event_fake,
    )
    state = build_state()

    status, data = state._read_chunk(object(), time.monotonic() + 5.0, 2)

    assert status == named_pipe.ERROR_MORE_DATA, "continuation status lost"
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
