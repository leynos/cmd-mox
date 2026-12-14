"""Message-size bound tests for the named-pipe transport.

These tests drive the shared size-bounded reader through the scriptable fakes
and assert the limit, the byte count, and the reader wiring.
"""

from __future__ import annotations

import threading
import time

import pytest

from cmd_mox.ipc import _observability, named_pipe
from cmd_mox.ipc.windows import PipeMessageTooLargeError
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
    _run_worker,
    _worker_events,
)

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

    monkeypatch.setattr(named_pipe.serving, "_request_pipeline", record_dispatch)
    handle = object()

    with _observability.capture_ipc_events() as events:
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
