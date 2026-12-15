"""Deadline and setup-expiry tests for the named-pipe read path.

These tests cover capped waits, in-budget completion, and the cancelling drain
that must precede buffer release.
"""

from __future__ import annotations

import time
import typing as typ
import weakref

if typ.TYPE_CHECKING:
    import collections.abc as cabc

import pytest

from cmd_mox.ipc import deadline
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
from cmd_mox.unittests.test_ipc_deadline import _FakeClock

# ---------------------------------------------------------------------------
# Message-size bound
# ---------------------------------------------------------------------------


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
                "poll_overlapped_result",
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
        """Record the success-path drain and prove the buffer is still alive."""
        self.order.append("drain")
        assert self.live, "no buffer was allocated before the drain"
        assert self.live[0]() is not None, "the buffer was released before the drain"
        return self._originals["get_overlapped_result"](handle, overlapped)

    def _poll_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Record the bounded cancellation drain and prove the buffer is alive."""
        self.order.append("drain")
        assert self.live, "no buffer was allocated before the drain"
        assert self.live[0]() is not None, "the buffer was released before the drain"
        return self._originals["poll_overlapped_result"](handle, overlapped)

    def _close_handle(self, handle: object) -> None:
        """Record the event release."""
        self.order.append("close")
        return self._originals["close_handle"](handle)


def _raise_wait_failure(_handles: object, _wait_ms: int) -> int:
    """Fail a wait without a result code."""
    msg = "wait failed"
    raise OSError(msg)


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

    def wait_for_overlapped(_handles: object, _wait_ms: int) -> int:
        """Finish the read at the parameterized moment."""
        clock.now = started + finish_offset
        return FakeWin32Event.WAIT_OBJECT_0

    monkeypatch.setattr(state._backend, "wait", wait_for_overlapped)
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

    real_read = state._backend.read_file

    def read_file(
        handle: object, buffer: cabc.Buffer, overlapped: object
    ) -> tuple[int, cabc.Buffer]:
        """Complete the read synchronously at the parameterized moment."""
        clock.now = started + finish_offset
        return real_read(handle, buffer, overlapped)

    monkeypatch.setattr(state._backend, "read_file", read_file)
    handle = object()

    if completes:
        status, data = state._read_chunk(handle, started + 5.0, 8)
        assert data == b"hi", "an in-budget synchronous read lost its bytes"
        assert status == 0, "an in-budget synchronous read reported a status"
    else:
        with pytest.raises(PipeReadCancelled) as excinfo:
            state._read_chunk(handle, started + 5.0, 8)
        assert excinfo.value.timed_out is True, "the late sync read was not a timeout"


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
    monkeypatch.setattr(state._backend, "wait", _raise_wait_failure)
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
