"""Tests for bounded reply delivery on the named-pipe transport.

The transport is Windows-only, so every test drives it through the scriptable
``pywin32`` fakes. Each case scripts the overlapped write and the peer-close
probe read, so the delivered bytes, the confirmation, the cancellation path,
and the bounded worker event can all be asserted without native pipes.
"""

from __future__ import annotations

import logging
import time
import types
import typing as typ

import pytest

from cmd_mox.ipc import _named_pipe_reply, _observability, deadline, named_pipe
from cmd_mox.ipc._server_core import _RequestResult
from cmd_mox.ipc.windows import (
    ERROR_BROKEN_PIPE,
    ERROR_IO_PENDING,
    ERROR_NO_DATA,
    PIPE_CHUNK_SIZE,
)
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    FakeEventHandle,
    FakeNamedPipeBackend,
    FakeWin32Event,
    FakeWin32File,
    FakeWinError,
    PatchWin32,
    ScriptedRead,
    ScriptedWrite,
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
from cmd_mox.unittests.test_ipc_deadline import _FakeClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _answer_with(monkeypatch: pytest.MonkeyPatch, response: bytes | None) -> None:
    """Make the request pipeline answer with *response* bytes."""

    def pipeline(_outer: object, _raw: bytes, _transport: str) -> _RequestResult:
        """Return a canned pipeline result.

        Returns
        -------
        _RequestResult
            The canned response and no correlation identifier.
        """
        return _RequestResult(response_bytes=response, correlation_id=None)

    monkeypatch.setattr(named_pipe.serving, "_request_pipeline", pipeline)


def _patch_request(
    monkeypatch: pytest.MonkeyPatch,
    state: named_pipe._NamedPipeState,
    raw: bytes | None = b"request",
) -> list[float]:
    """Replace the request read, recording the deadline it was given.

    Returns
    -------
    list[float]
        Collects the deadline passed to each request read.
    """
    deadlines: list[float] = []

    def read(_handle: object, deadline: float) -> bytes | None:
        """Record the deadline and return the canned request."""
        deadlines.append(deadline)
        return raw

    monkeypatch.setattr(state, "_read_request", read)
    return deadlines


def _assert_no_error_log(caplog: pytest.LogCaptureFixture) -> None:
    """Assert the reply failure stayed out of the error log."""
    assert not [
        record
        for record in caplog.records
        if record.name == "cmd_mox.ipc.named_pipe" and record.levelno >= logging.ERROR
    ], "a bounded reply failure was logged as an error"


def _assert_single_completion(
    events: cabc.Sequence[_observability.ObservabilityEvent], category: str | None
) -> _observability.IPCEvent:
    """Assert exactly one completed event carries *category*.

    Returns
    -------
    _observability.IPCEvent
        The completed event the worker emitted.
    """
    [completed] = _worker_events(events, "completed")
    assert completed.error_category == category, "wrong completion category"
    _assert_bounded(completed)
    return completed


def test_reply_delivery_confirms_a_client_close(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The peer-close probe confirms a completed reply."""
    file_fake, pipe_fake = patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite()],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        )
    )
    state = build_state()
    handle = object()
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_ipc_events() as events:
        slot = _run_worker(state, handle)

    _assert_single_completion(events, None)
    assert [(h, payload) for h, payload, _ in file_fake.overlapped_writes] == [
        (handle, b"reply")
    ], "the reply did not reach the overlapped write"
    assert file_fake.read_calls == 1, "delivery was not confirmed by a probe read"
    assert (
        len([
            handle for handle in file_fake.closed if isinstance(handle, FakeEventHandle)
        ])
        == 2
    ), "an overlapped event handle was leaked"
    assert closed_pipe_handles(file_fake) == [handle], "the client handle leaked"
    assert pipe_fake.disconnected == [handle], "the client was not disconnected"
    assert slot.released, "the permit was not released"


def test_reply_larger_than_one_pipe_chunk_is_one_message(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply past the chunk size is written as one message, not fragments.

    The client reads with the same chunk size and continues while Windows
    reports ``ERROR_MORE_DATA``, so splitting the reply into separate
    ``WriteFile`` calls would deliver only its first chunk.
    """
    payload = b"x" * (PIPE_CHUNK_SIZE + 1)
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite()],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        )
    )
    state = build_state()
    _answer_with(monkeypatch, payload)
    _patch_request(monkeypatch, state)

    with _observability.capture_ipc_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, None)
    [(_handle, written, _overlapped)] = file_fake.overlapped_writes
    assert written == payload, "the reply was split or truncated across writes"


def test_pending_reply_write_uses_the_connection_budget(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending write is awaited under the shared connection deadline."""
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite(status=ERROR_IO_PENDING)],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        ),
        win32event=event_fake,
    )
    state = build_state(outer_timeout=1.0)
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_ipc_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, None)
    [(_handles, _wait_all, wait_ms)] = event_fake.waits
    assert 0 < wait_ms <= 1000, "the write wait did not use the connection budget"


def _assert_reply_phase_times_out(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    file_spec: FakeWin32File,
    *,
    expected_read_calls: int,
) -> None:
    """Serve one reply whose scripted phase outlives the connection budget."""
    file_fake, _pipe_fake = patch_win32(
        file_spec, win32event=FakeWin32Event([FakeWin32Event.WAIT_TIMEOUT])
    )
    state = build_state()
    _clocked_wait(state, monkeypatch)
    handle = object()
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_ipc_events() as events:
        slot = _run_worker(state, handle)

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "response_dropped",
        "timeout",
    ), "wrong reply timeout category"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"
    assert file_fake.cancelled == [handle], "the pending operation was not cancelled"
    assert file_fake.read_calls == expected_read_calls, "the probe read count changed"
    assert closed_pipe_handles(file_fake) == [handle], "the client handle leaked"
    assert slot.released, "the permit was not released"


@pytest.mark.parametrize("phase", ["write", "confirmation"])
def test_a_reply_phase_that_outlives_the_budget_times_out(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    """A stalled write and an unanswered probe read both time the worker out.

    A pending write is cancelled before the peer is probed; a pending probe
    read is cancelled after one attempt. Either way the client handle is
    released and no error is logged.
    """
    if phase == "write":
        file_spec = FakeWin32File(writes=[ScriptedWrite(status=ERROR_IO_PENDING)])
        expected_read_calls = 0
    else:
        file_spec = FakeWin32File(
            writes=[ScriptedWrite()],
            reads=[ScriptedRead(status=ERROR_IO_PENDING)],
        )
        expected_read_calls = 1

    _assert_reply_phase_times_out(
        patch_win32,
        monkeypatch,
        file_spec,
        expected_read_calls=expected_read_calls,
    )


def test_a_wait_failure_still_cancels_the_pending_operation(
    fake_backend: FakeNamedPipeBackend,
    patch_win32: PatchWin32,
) -> None:
    """A wait that raises still cancels and drains the pending operation.

    The drain runs before the wait's own error escapes, so the kernel stops
    writing into the probe buffer before it is released.
    """
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(writes=[ScriptedWrite(status=ERROR_IO_PENDING)])
    )
    failure = RuntimeError("wait failed")

    def wait(_handles: object, _timeout_ms: int) -> int:
        """Fail the wait the way an unexpected Win32 error would."""
        raise failure

    delivery = _named_pipe_reply.ReplyDelivery(fake_backend, wait=wait)
    handle = object()

    with pytest.raises(RuntimeError) as excinfo:
        delivery.deliver(handle, b"reply", time.monotonic() + 5.0)

    assert excinfo.value is failure, "the wait error was replaced by its cleanup"
    assert file_fake.cancelled == [handle], "the pending write was not cancelled"


def _raise_no_data(_handle: object, _buffer: object, _overlapped: object) -> object:
    """Report the peer closed, as a completed probe read does."""
    raise FakeWinError(ERROR_NO_DATA)


def _recording_backend(
    results: list[int],
) -> tuple[types.SimpleNamespace, list[int], list[tuple[object, object]]]:
    """Build a minimal backend whose wait yields *results* in order.

    Returns
    -------
    tuple
        The backend, the recorded wait budgets, and the recorded cancellations.
    """
    waits: list[int] = []
    cancels: list[tuple[object, object]] = []
    remaining = iter(results)

    def wait(_handles: object, timeout_ms: int) -> int:
        """Record the asked-for wait and return the next scripted result."""
        waits.append(timeout_ms)
        return next(remaining)

    def cancel(handle: object, overlapped: object) -> None:
        """Record the cancelled operation and its drain target."""
        cancels.append((handle, overlapped))

    backend = types.SimpleNamespace(
        WAIT_OBJECT_0=FakeWin32Event.WAIT_OBJECT_0,
        WAIT_TIMEOUT=FakeWin32Event.WAIT_TIMEOUT,
        error=FakeWinError,
        wait=wait,
        create_overlapped=lambda: ("overlapped", "event"),
        write_file=lambda _h, _p, overlapped: (ERROR_IO_PENDING, overlapped),
        allocate_read_buffer=bytearray,
        read_file=_raise_no_data,
        get_overlapped_result=lambda _h, _o: len(b"reply"),
        poll_overlapped_result=lambda _h, _o: len(b"reply"),
        cancel_io=cancel,
        close_handle=lambda _h: None,
    )
    return backend, waits, cancels


def test_a_capped_reply_wait_rechecks_the_deadline_before_cancelling() -> None:
    """A finite-wait cap expiring re-waits while the deadline still has budget.

    A budget beyond the Win32 finite-wait cap is waited in capped slices, so a
    slice timeout is not the deadline. Cancelling the pending write there would
    abandon a reply with most of the reply budget left.
    """
    backend, waits, cancels = _recording_backend([
        FakeWin32Event.WAIT_TIMEOUT,
        FakeWin32Event.WAIT_OBJECT_0,
    ])
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
    )

    delivery.deliver(object(), b"reply", time.monotonic() + 1e9)

    assert waits == [deadline.MAX_FINITE_WAIT_MS] * 2, (
        "the capped slices did not use the largest finite wait"
    )
    assert not cancels, "the pending write was cancelled with budget remaining"


@pytest.mark.parametrize(
    ("finish_offset", "delivered"),
    [
        pytest.param(4.5, True, id="before-expiry"),
        pytest.param(5.0, False, id="at-expiry"),
        pytest.param(5.5, False, id="after-expiry"),
    ],
)
def test_reply_wait_accepts_a_completion_only_inside_the_budget(
    finish_offset: float, *, delivered: bool
) -> None:
    """A completion at or past the deadline is cancelled and reported expired."""
    started = time.monotonic()
    clock = _FakeClock(started)
    backend, _waits, cancels = _recording_backend([FakeWin32Event.WAIT_OBJECT_0])

    def wait(_handles: object, _wait_ms: int) -> int:
        """Finish the operation at the parameterized moment."""
        clock.now = started + finish_offset
        return FakeWin32Event.WAIT_OBJECT_0

    backend.wait = wait
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        clock=clock,
    )

    if delivered:
        assert delivery.deliver(object(), b"reply", started + 5.0) is True, (
            "an in-budget reply was not confirmed"
        )
        assert not cancels, "an in-budget completion was cancelled"
    else:
        with pytest.raises(_named_pipe_reply.ReplyTimeoutError):
            delivery.deliver(object(), b"reply", started + 5.0)
        assert cancels, "the late completion was not cancelled and drained"


def test_request_read_and_reply_share_one_deadline(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow request read leaves the reply only the rest of the budget.

    Both the read and the reply derive their budget from one connection
    deadline, so a reply that started a fresh budget would wait longer than the
    remainder the read left. The reply's wait is observed here to prove it uses
    the same deadline.
    """
    now = [100.0]
    event_fake = FakeWin32Event()
    backend = FakeNamedPipeBackend(
        win32file=FakeWin32File(
            writes=[ScriptedWrite(status=ERROR_IO_PENDING)],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        ),
        win32event=event_fake,
    )
    state = build_state(outer_timeout=2.0)
    state._backend = backend
    state._clock = lambda: now[0]
    _answer_with(monkeypatch, b"reply")
    monkeypatch.setattr(
        state, "connection_deadline", lambda: now[0] + state.outer.timeout
    )
    deadlines: list[float] = []

    def read(_handle: object, deadline: float) -> bytes:
        """Spend most of the connection budget reading the request."""
        deadlines.append(deadline)
        now[0] += 1.5
        return b"request"

    monkeypatch.setattr(state, "_read_request", read)

    _run_worker(state, object())

    [deadline] = deadlines
    assert deadline == pytest.approx(102.0), (
        "the read did not use the configured timeout"
    )
    [(_handles, _wait_all, wait_ms)] = event_fake.waits
    assert wait_ms == 500, "the reply started a fresh budget instead of the remainder"
