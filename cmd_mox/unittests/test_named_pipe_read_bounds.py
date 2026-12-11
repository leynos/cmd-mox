"""Tests for the named-pipe transport's message-size and read-deadline bounds.

The transport is Windows-only, so these tests drive it through the scriptable
``pywin32`` fakes in :mod:`cmd_mox.unittests._named_pipe_fakes`. They cover the
maximum message size, the chunked overlapped read, and the cancellable
deadline-aware wait, plus the bounded events each path emits.
"""

from __future__ import annotations

import logging
import threading
import time
import typing as typ
import weakref

if typ.TYPE_CHECKING:
    import collections.abc as cabc

import pytest

from cmd_mox.ipc import _observability, deadline, named_pipe
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc._server_core import _RequestResult
from cmd_mox.ipc.windows import ERROR_IO_PENDING, PipeMessageTooLargeError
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
from cmd_mox.unittests.test_ipc_deadline import _FakeClock

# ---------------------------------------------------------------------------
# Message-size bound
# ---------------------------------------------------------------------------


@pytest.fixture(name="small_limits")
def small_limits_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the chunk and message limits so tests stay cheap."""
    monkeypatch.setattr(named_pipe, "PIPE_CHUNK_SIZE", 4)
    monkeypatch.setattr(named_pipe, "MAX_MESSAGE_SIZE", 8)


@pytest.mark.usefixtures("small_limits")
def test_read_request_rejects_an_oversized_multi_chunk_message(
    patch_win32: PatchWin32,
) -> None:
    """Three four-byte chunks exceed an eight-byte limit and are refused."""
    patch_win32(
        FakeWin32File(
            reads=[
                ScriptedRead(data=b"abcd", more=True),
                ScriptedRead(data=b"efgh", more=True),
                ScriptedRead(data=b"ijkl"),
            ]
        )
    )
    state = build_state()

    with pytest.raises(PipeMessageTooLargeError) as excinfo:
        state._read_request(object(), time.monotonic() + 5.0)

    assert excinfo.value.received == 12, "byte count not reported"
    assert excinfo.value.limit == 8, "limit not reported"


@pytest.mark.usefixtures("small_limits")
def test_read_request_accepts_a_message_exactly_at_the_limit(
    patch_win32: PatchWin32,
) -> None:
    """Two four-byte chunks meet the eight-byte limit exactly."""
    patch_win32(
        FakeWin32File(
            reads=[
                ScriptedRead(data=b"abcd", more=True),
                ScriptedRead(data=b"efgh"),
            ]
        )
    )

    assert (
        build_state()._read_request(object(), time.monotonic() + 5.0) == b"abcdefgh"
    ), "boundary rejected"


def test_oversized_read_is_rejected_without_dispatch(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oversized message is refused before the request pipeline runs."""
    file_fake, pipe_fake = patch_win32()
    state = build_state()
    state._client_slots = threading.BoundedSemaphore(1)
    dispatched: list[bytes] = []

    def reject_read(_handle: object, _deadline: float) -> bytes:
        """Simulate a read that exceeds the message size limit."""
        raise PipeMessageTooLargeError(received=12, limit=8)

    monkeypatch.setattr(state, "_read_request", reject_read)

    def record_dispatch(_outer: object, raw: bytes, _transport: str) -> bytes:
        """Record any request that incorrectly reaches the dispatcher.

        Returns
        -------
        bytes
            A sentinel response if the oversized request is dispatched.
        """
        dispatched.append(raw)
        return b"response"

    monkeypatch.setattr(named_pipe, "_request_pipeline", record_dispatch)
    handle = object()

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    rejected = _worker_events(events, "read_size_rejected")
    assert len(rejected) == 1, "the oversize rejection was not reported"
    assert rejected[0].message_size == 12, "message size was not reported"
    assert rejected[0].error_category == "PipeMessageTooLargeError", "wrong category"
    assert rejected[0].duration_ms is None, "rejection must not report a duration"
    _assert_bounded(rejected[0])
    assert not dispatched, "an oversized request reached the pipeline"
    assert slot.released, "permit was not released"
    assert pipe_fake.disconnected == [handle], "handle was not disconnected"
    assert closed_pipe_handles(file_fake) == [handle], "handle was not closed"


def test_read_request_forwards_handle_backend_and_bounds(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared reader receives its handle, backend views, and bounds."""
    patch_win32()
    state = build_state()
    handle = object()
    deadline = time.monotonic() + 5.0
    calls: list[tuple[object, object, object, named_pipe.PipeReadOptions]] = []
    chunks: list[tuple[object, float, int]] = []

    def read_message(
        handle_arg: object,
        *,
        win32file: object,
        pywintypes: object,
        options: named_pipe.PipeReadOptions,
    ) -> bytes:
        """Record the shared reader's arguments and return raw bytes."""
        calls.append((handle_arg, win32file, pywintypes, options))
        return b"raw"

    def read_chunk(
        chunk_handle: object, chunk_deadline: float, chunk_size: int
    ) -> tuple[int, bytes]:
        """Record the chunk request delegated to by the options' reader."""
        chunks.append((chunk_handle, chunk_deadline, chunk_size))
        return 0, b"raw"

    monkeypatch.setattr(named_pipe, "read_pipe_message", read_message)
    monkeypatch.setattr(state, "_read_chunk", read_chunk)

    assert state._read_request(handle, deadline) == b"raw", "the read result changed"

    [(forwarded, win32file, pywintypes, options)] = calls
    assert forwarded is handle, "the client handle was not forwarded"
    assert win32file is state._backend.win32file, "the win32file view was not forwarded"
    assert pywintypes is state._backend.pywintypes, (
        "the pywintypes view was not forwarded"
    )
    assert options.chunk_size == named_pipe.PIPE_CHUNK_SIZE, "wrong chunk size"
    assert options.max_bytes == named_pipe.MAX_MESSAGE_SIZE, "wrong message bound"
    reader = options.read_chunk
    assert reader is not None, "the bounded reader was not supplied"
    assert reader(8) == (0, b"raw"), "the bounded reader did not reach the transport"
    assert chunks == [(handle, deadline, 8)], (
        "the bounded reader did not share the handle and deadline"
    )


# ---------------------------------------------------------------------------
# Cancellable, deadline-aware read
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


def test_a_capped_read_wait_rechecks_the_deadline_before_cancelling(
    patch_win32: PatchWin32,
) -> None:
    """A finite cap expiring is not the deadline, so the read keeps waiting.

    A budget beyond the Win32 finite-wait cap is waited in capped slices. The
    first slice timing out must re-wait on the same pending read; treating it
    as expiry would cancel I/O while most of the budget remains.
    """
    event_fake = FakeWin32Event([
        FakeWin32Event.WAIT_TIMEOUT,
        FakeWin32Event.WAIT_OBJECT_0,
    ])
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=event_fake,
    )
    state = build_state()

    status, data = state._read_chunk(object(), time.monotonic() + 1e9, 8)

    assert data == b"hi", "the capped wait did not keep waiting for the read"
    assert status != ERROR_IO_PENDING, "the completed read still reported a status"
    assert [wait[2] for wait in event_fake.waits] == [
        deadline.MAX_FINITE_WAIT_MS,
        deadline.MAX_FINITE_WAIT_MS,
    ], "the capped slices did not use the largest finite wait"
    assert not file_fake.cancelled, "the read was cancelled with budget remaining"


@pytest.mark.parametrize(
    ("finish_offset", "completes"),
    [
        pytest.param(4.5, True, id="before-expiry"),
        pytest.param(5.0, False, id="at-expiry"),
        pytest.param(5.5, False, id="after-expiry"),
    ],
)
def test_read_chunk_accepts_a_completion_only_inside_the_budget(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    finish_offset: float,
    *,
    completes: bool,
) -> None:
    """A read that finishes at or past the deadline is cancelled, not accepted."""
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
    )
    state = build_state()
    started = time.monotonic()
    clock = _FakeClock(started)
    state._clock = clock

    def wait_for_overlapped(_event: object, _wait_ms: int) -> int:
        """Finish the read at the parameterized moment."""
        clock.now = started + finish_offset
        return FakeWin32Event.WAIT_OBJECT_0

    monkeypatch.setattr(state, "_wait_for_overlapped", wait_for_overlapped)
    handle = object()

    if completes:
        status, data = state._read_chunk(handle, started + 5.0, 8)
        assert data == b"hi", "an in-budget read did not return its bytes"
        assert status == 0, "an in-budget read reported a pending status"
        assert not file_fake.cancelled, "an in-budget read was cancelled"
    else:
        with pytest.raises(PipeReadCancelled) as excinfo:
            state._read_chunk(handle, started + 5.0, 8)
        assert excinfo.value.timed_out is True, "the late read was not a timeout"
        assert file_fake.cancelled == [handle], "the late read was not cancelled"


@pytest.mark.parametrize(
    ("finish_offset", "completes"),
    [
        pytest.param(4.5, True, id="before-expiry"),
        pytest.param(5.0, False, id="at-expiry"),
        pytest.param(5.5, False, id="after-expiry"),
    ],
)
def test_synchronous_read_accepts_a_completion_only_inside_the_budget(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    finish_offset: float,
    *,
    completes: bool,
) -> None:
    """A read that completes synchronously past the deadline is cancelled."""
    _file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=0)]),
    )
    state = build_state()
    started = time.monotonic()
    clock = _FakeClock(started)
    state._clock = clock

    real_start = state._start_overlapped_read

    def start_read(_handle: object, _buffer: cabc.Buffer, _overlapped: object) -> int:
        """Complete the read synchronously at the parameterized moment."""
        clock.now = started + finish_offset
        return real_start(_handle, _buffer, _overlapped)

    monkeypatch.setattr(state, "_start_overlapped_read", start_read)
    handle = object()

    if completes:
        status, data = state._read_chunk(handle, started + 5.0, 8)
        assert data == b"hi", "an in-budget synchronous read lost its bytes"
        assert status == 0, "an in-budget synchronous read reported a status"
    else:
        with pytest.raises(PipeReadCancelled) as excinfo:
            state._read_chunk(handle, started + 5.0, 8)
        assert excinfo.value.timed_out is True, "the late sync read was not a timeout"


class _WeakBuffer(bytearray):
    """Bytearray subclass that supports weak references."""


class _BackendTrace:
    """Records backend call order and weakly tracks the read buffer."""

    def __init__(self, backend: object) -> None:
        """Bind the backend and its original methods."""
        self.backend = backend
        self.order: list[str] = []
        self.live: list[weakref.ReferenceType[object]] = []
        self._originals = {
            name: getattr(backend, name)
            for name in (
                "allocate_read_buffer",
                "read_file",
                "cancel_io",
                "get_overlapped_result",
                "close_handle",
            )
        }

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace each backend method with its recording wrapper."""
        for name in self._originals:
            monkeypatch.setattr(self.backend, name, getattr(self, f"_{name}"))

    def _allocate_read_buffer(self, size: int) -> cabc.Buffer:
        """Record the allocation, keeping only a weak reference."""
        buffer = _WeakBuffer(self._originals["allocate_read_buffer"](size))
        self.live.append(weakref.ref(buffer))
        self.order.append("allocate")
        return buffer

    def _read_file(
        self, handle: object, _buffer: object, overlapped: object
    ) -> tuple[int, object]:
        """Record the read, passing the fake a scratch buffer."""
        self.order.append("read")
        return self._originals["read_file"](handle, bytearray(8), overlapped)

    def _cancel_io(self, handle: object, overlapped: object) -> None:
        """Record the cancellation request."""
        self.order.append("cancel")
        return self._originals["cancel_io"](handle, overlapped)

    def _get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Record the drain and prove the production buffer is still alive."""
        self.order.append("drain")
        assert self.live, "no buffer was allocated before the drain"
        assert self.live[0]() is not None, "the buffer was released before the drain"
        return self._originals["get_overlapped_result"](handle, overlapped)

    def _close_handle(self, handle: object) -> None:
        """Record the event release."""
        self.order.append("close")
        return self._originals["close_handle"](handle)


def _raise_wait_failure(_event: object, _wait_ms: int) -> int:
    """Fail a wait without a result code."""
    msg = "wait failed"
    raise OSError(msg)


def test_read_wait_failure_cancels_and_drains_before_releasing_the_event(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait that raises cancels, drains, and only then releases the event.

    A failed wait does not establish that the read completed, so the pending
    operation must be cancelled and drained while its buffer is still alive.
    The test keeps only a weak reference to that buffer, so it proves the
    production code retained it rather than retaining it itself.
    """
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(status=ERROR_IO_PENDING)]),
    )
    state = build_state()
    trace = _BackendTrace(state._backend)
    trace.install(monkeypatch)
    monkeypatch.setattr(state, "_wait_for_overlapped", _raise_wait_failure)
    handle = object()

    with pytest.raises(OSError, match="wait failed"):
        state._read_chunk(handle, time.monotonic() + 5.0, 8)

    assert trace.order == ["allocate", "read", "cancel", "drain", "close"], (
        "the pending read was not cancelled and drained before release"
    )
    assert trace.live[0]() is None, "the test itself kept the buffer alive"
    assert file_fake.cancelled == [handle], "the pending read was not cancelled"


def test_read_setup_expiry_refuses_to_issue_the_read(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget spent while preparing the read stops it before any I/O."""
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=0)]),
    )
    state = build_state()
    started = time.monotonic()
    clock = _FakeClock(started)
    state._clock = clock
    real_create = state._backend.create_overlapped

    def create_late() -> tuple[object, object]:
        """Spend the whole budget while creating the overlapped structure."""
        clock.now = started + 5.5
        return real_create()

    monkeypatch.setattr(state._backend, "create_overlapped", create_late)

    with pytest.raises(PipeReadCancelled) as excinfo:
        state._read_chunk(object(), started + 5.0, 8)

    assert excinfo.value.timed_out is True, "setup expiry was not a timeout"
    assert file_fake.read_calls == 0, "the read was issued without budget"


# ---------------------------------------------------------------------------
# Request dispatch, reply delivery, and terminal worker events
# ---------------------------------------------------------------------------


def _request_result(response_bytes: bytes | None) -> _RequestResult:
    """Build the pipeline result carrying *response_bytes*."""
    return _RequestResult(response_bytes=response_bytes, correlation_id=None)


def test_dispatch_request_forwards_the_request_and_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline and delivery receive the request's exact identities."""
    state = build_state()
    handle = object()
    deadline = 42.0
    raw = b"raw"
    pipeline_calls: list[tuple[object, object, object]] = []

    def pipeline(outer: object, request: object, transport: object) -> _RequestResult:
        """Record the pipeline call and return a reply to deliver."""
        pipeline_calls.append((outer, request, transport))
        return _request_result(b"reply")

    monkeypatch.setattr(named_pipe, "_request_pipeline", pipeline)
    delivery_calls: list[tuple[object, object, object]] = []

    def deliver(
        delivered_handle: object, payload: object, delivered_deadline: object
    ) -> bool:
        """Record the delivery and confirm it."""
        delivery_calls.append((delivered_handle, payload, delivered_deadline))
        return True

    monkeypatch.setattr(state, "_deliver_reply", deliver)

    assert state._dispatch_request(handle, raw, deadline) is None, "delivery failed"

    [(outer, request, transport)] = pipeline_calls
    assert outer is state.outer, "the pipeline received another server"
    assert request is raw, "the pipeline received other request bytes"
    assert transport == "named_pipe", "the pipeline transport label changed"
    assert delivery_calls == [(handle, b"reply", deadline)], (
        "the reply was delivered on another operation"
    )


def test_dispatch_request_skips_a_missing_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer that disconnected before sending a request runs no pipeline."""
    state = build_state()
    pipeline_calls: list[object] = []

    def pipeline(*args: object) -> _RequestResult:
        """Record any pipeline call that should not happen."""
        pipeline_calls.append(args)
        return _request_result(b"reply")

    monkeypatch.setattr(named_pipe, "_request_pipeline", pipeline)
    monkeypatch.setattr(
        state,
        "_deliver_reply",
        lambda *_args: pytest.fail("a missing request was answered"),
    )

    assert state._dispatch_request(object(), None, 42.0) is None
    assert pipeline_calls == [], "a missing request reached the pipeline"


def test_dispatch_request_skips_delivery_without_a_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipeline result with no response bytes owes no delivery."""
    state = build_state()
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(None),
    )
    monkeypatch.setattr(
        state,
        "_deliver_reply",
        lambda *_args: pytest.fail("an empty response was delivered"),
    )

    # The delivery stub fails the test if an empty response is delivered.
    assert state._dispatch_request(object(), b"raw", 42.0) is None


def test_dispatch_request_reports_an_unconfirmed_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that sends more data leaves delivery unconfirmed."""
    state = build_state()
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )
    monkeypatch.setattr(state, "_deliver_reply", lambda *_args: False)

    assert state._dispatch_request(object(), b"raw", 42.0) == "PipeError", (
        "the unconfirmed delivery category changed"
    )


def test_dispatch_request_delivers_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty response is still a response and must be delivered."""
    state = build_state()
    handle = object()
    deadline = 42.0
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(b""),
    )
    deliveries: list[tuple[object, object, object]] = []

    def deliver(
        delivered_handle: object, payload: object, delivered_deadline: object
    ) -> bool:
        """Record the delivery of the empty response."""
        deliveries.append((delivered_handle, payload, delivered_deadline))
        return True

    monkeypatch.setattr(state, "_deliver_reply", deliver)

    assert state._dispatch_request(handle, b"raw", deadline) is None

    assert deliveries == [(handle, b"", deadline)], (
        "an empty response was treated as no response"
    )


def test_deliver_reply_injects_the_transport_collaborators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reply delivery receives the backend, the wait/cancel seams, and clock."""
    state = build_state()
    handle = object()
    deadline = 42.0
    records: list[tuple[object, ...]] = []

    class RecordingDelivery:
        """Stand-in for :class:`ReplyDelivery` that records its wiring."""

        def __init__(
            self,
            backend: object,
            *,
            wait: object,
            cancel: object,
            clock: object,
        ) -> None:
            """Record the collaborators the transport injected."""
            records.append(("init", backend, wait, cancel, clock))

        def deliver(self, target: object, payload: object, budget: object) -> bool:
            """Record the delivery and confirm it."""
            records.append(("deliver", target, payload, budget))
            return True

    monkeypatch.setattr(named_pipe, "ReplyDelivery", RecordingDelivery)

    assert state._deliver_reply(handle, b"payload", deadline) is True

    init = records[0]
    assert init[0] == "init", "the delivery was not constructed"
    assert init[1] is state._backend, "the delivery used another backend"
    assert init[2] == state._wait_for_overlapped, "the delivery used another wait"
    assert init[3] == state._cancel_overlapped, "the delivery used another cancel"
    assert init[4] is state._clock, "the delivery used another clock"
    assert records[1] == ("deliver", handle, b"payload", deadline), (
        "the delivery received another operation"
    )


def test_reply_timeout_event_distinguishes_stop_from_deadline() -> None:
    """A reply timeout is a shutdown completion or a deadline timeout."""
    state = build_state()
    started = time.perf_counter()

    expired = state._reply_timeout_event(started)

    assert expired.outcome == "timeout", "an expired reply was misreported"
    assert expired.error_category == "Timeout", "wrong reply timeout category"
    assert expired.duration_ms is None, "a timeout must not report a duration"

    state.stop_event.set()
    stopped = state._reply_timeout_event(started)

    assert stopped.outcome == "completed", "a shutdown was misreported"
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"
    assert stopped.duration_ms is not None, "the shutdown completion lost its duration"
    assert stopped.duration_ms >= 0, "the completion duration was negative"


def test_cancellation_event_distinguishes_timeout_from_shutdown() -> None:
    """A cancelled read is a deadline timeout or a shutdown completion."""
    state = build_state()
    started = time.perf_counter()

    timed_out = state._cancellation_event(PipeReadCancelled(timed_out=True), started)

    assert timed_out.outcome == "timeout", "a read timeout was misreported"
    assert timed_out.error_category == "ReadTimeout", "wrong read timeout category"
    assert timed_out.duration_ms is None, "a timeout must not report a duration"

    stopped = state._cancellation_event(PipeReadCancelled(timed_out=False), started)

    assert stopped.outcome == "completed", "a shutdown was misreported"
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"
    assert stopped.duration_ms is not None, "the shutdown completion lost its duration"


def test_serve_one_request_shares_one_deadline_with_dispatch(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read and dispatch receive one deadline derived from the server."""
    patch_win32()
    state = build_state(outer_timeout=2.5)
    handle = object()
    deadline = 987.5
    computed: list[float] = []

    def compute(timeout: float) -> float:
        """Record the configured timeout and return a shared deadline."""
        computed.append(timeout)
        return deadline

    monkeypatch.setattr(named_pipe, "compute_deadline", compute)
    reads: list[tuple[object, object]] = []

    def read(read_handle: object, read_deadline: object) -> bytes:
        """Record the read and return a raw request."""
        reads.append((read_handle, read_deadline))
        return b"raw"

    monkeypatch.setattr(state, "_read_request", read)
    dispatches: list[tuple[object, object, object]] = []

    def dispatch(
        dispatch_handle: object, raw: object, dispatch_deadline: object
    ) -> str:
        """Record the dispatch and report an unconfirmed delivery."""
        dispatches.append((dispatch_handle, raw, dispatch_deadline))
        return "PipeError"

    monkeypatch.setattr(state, "_dispatch_request", dispatch)

    with _observability.capture_events() as events:
        state._serve_one_request(handle, time.perf_counter())

    assert computed == [2.5], "the deadline did not use the server timeout"
    assert reads == [(handle, deadline)], "the read used another deadline"
    assert dispatches == [(handle, b"raw", deadline)], "dispatch lost the shared budget"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "PipeError", "the dispatch result was dropped"
    assert completed.duration_ms is not None, "the completion lost its duration"


def test_serve_one_request_reports_a_reply_timeout(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reply that outlives its budget becomes a terminal timeout event."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    patch_win32()
    state = build_state()

    def fail_read(_handle: object, _deadline: object) -> bytes:
        """Simulate a reply delivery that exhausted the budget."""
        raise TimeoutError

    monkeypatch.setattr(state, "_read_request", fail_read)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [timed_out] = _worker_events(events, "timeout")
    assert timed_out.error_category == "Timeout", "wrong reply timeout category"
    assert caplog.records == [], "a reply timeout was logged as a failure"


def test_serve_one_request_attributes_a_reply_timeout_to_shutdown(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply interrupted by shutdown completes rather than timing out."""
    patch_win32()
    state = build_state()
    state.stop_event.set()

    def fail_read(_handle: object, _deadline: object) -> bytes:
        """Simulate a reply interrupted by server shutdown."""
        raise TimeoutError

    monkeypatch.setattr(state, "_read_request", fail_read)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "ServerStopped", "wrong shutdown category"
    assert completed.duration_ms is not None, (
        "the shutdown completion lost its duration"
    )
    assert not _worker_events(events, "timeout"), "a shutdown was reported as a timeout"


def test_serve_one_request_reports_a_broken_pipe_without_logging(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A client disconnect is categorized with a duration and no error log."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    patch_win32()
    state = build_state()

    def fail_read(_handle: object, _deadline: object) -> bytes:
        """Simulate the client closing the pipe."""
        raise FakeWinError(named_pipe.ERROR_BROKEN_PIPE)

    monkeypatch.setattr(state, "_read_request", fail_read)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "BrokenPipe", "wrong disconnect category"
    assert completed.duration_ms is not None, "the failure lost its duration"
    assert caplog.records == [], "a client disconnect was logged as a failure"


def test_serve_one_request_logs_an_unexpected_backend_error(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected backend failure is logged exactly and categorized."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    patch_win32()
    state = build_state()

    def fail_read(_handle: object, _deadline: object) -> bytes:
        """Simulate an unexpected backend failure."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(state, "_read_request", fail_read)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [record] = caplog.records
    assert record.levelno == logging.ERROR, "the handler failure level changed"
    assert record.getMessage() == "Named pipe handler failed", (
        "the handler failure diagnostic changed"
    )
    assert record.exc_info is not None, "the handler failure lost its exception"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "PipeError", "wrong backend failure category"


@pytest.mark.parametrize(
    ("winerror", "category"),
    [
        pytest.param(named_pipe.ERROR_BROKEN_PIPE, "BrokenPipe", id="broken-pipe"),
        pytest.param(named_pipe.ERROR_NO_DATA, "NoData", id="no-data"),
    ],
)
def test_serve_one_request_reports_a_reply_failure_without_logging(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
    category: str,
) -> None:
    """A reply lost to a disconnected client is bounded, quiet, and cleaned up."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    file_fake, pipe_fake = patch_win32()
    state = build_state()
    state._client_slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    def fail_delivery(*_args: object) -> bool:
        """Simulate the client disappearing while the reply is delivered."""
        raise FakeWinError(winerror)

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)
    handle = object()

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == category, "wrong reply failure category"
    assert completed.duration_ms is not None, "the failure lost its duration"
    _assert_bounded(completed)
    assert caplog.records == [], "a client disconnect was logged as a failure"
    assert slot.released, "the permit was not released"
    assert pipe_fake.disconnected == [handle], "the client was not disconnected"
    assert closed_pipe_handles(file_fake) == [handle], "the handle was not closed"
