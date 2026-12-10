"""Tests for the named-pipe transport's message-size and read-deadline bounds.

The transport is Windows-only, so these tests drive it through the scriptable
``pywin32`` fakes in :mod:`cmd_mox.unittests._named_pipe_fakes`. They cover the
maximum message size, the chunked overlapped read, and the cancellable
deadline-aware wait, plus the bounded events each path emits.
"""

from __future__ import annotations

import threading
import time
import typing as typ
import weakref

if typ.TYPE_CHECKING:
    import collections.abc as cabc

import pytest

from cmd_mox.ipc import _deadline, _observability, named_pipe
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc.windows import ERROR_IO_PENDING, PipeMessageTooLargeError
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    UNEXPECTED_WINERROR,
    FakeEventHandle,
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
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(reads=[ScriptedRead(data=b"hi", status=ERROR_IO_PENDING)]),
        win32event=FakeWin32Event([wait_result]),
    )
    state = build_state()
    _clocked_wait(state, monkeypatch)
    handle = object()

    with pytest.raises(PipeReadCancelled) as excinfo:
        state._read_chunk(handle, time.monotonic() + 5.0, 8)

    assert excinfo.value.timed_out is timed_out, "cancellation cause mismatch"
    assert file_fake.cancelled == [handle], "the pending read was not cancelled"
    assert any(isinstance(h, FakeEventHandle) for h in file_fake.closed), (
        "the overlapped event handle leaked"
    )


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
        _deadline.MAX_FINITE_WAIT_MS,
        _deadline.MAX_FINITE_WAIT_MS,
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
