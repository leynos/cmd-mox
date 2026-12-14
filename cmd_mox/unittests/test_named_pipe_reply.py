"""Tests for bounded reply delivery on the named-pipe transport.

The transport is Windows-only, so every test drives it through the scriptable
``pywin32`` fakes. Each case scripts the overlapped write and the peer-close
probe read, so the delivered bytes, the confirmation, the cancellation path,
and the bounded worker event can all be asserted without native pipes.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import time
import types
import typing as typ

import pytest

from cmd_mox.ipc import (
    _named_pipe_reply,
    _observability,
    _overlapped_io,
    deadline,
    named_pipe,
)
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
    _run_worker,
    _worker_events,
)
from cmd_mox.unittests.test_ipc_deadline import _FakeClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Error category each client-disconnect code is reported under.
_DISCONNECT_CATEGORIES = {
    ERROR_BROKEN_PIPE: "BrokenPipe",
    ERROR_NO_DATA: "NoData",
}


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

    monkeypatch.setattr(named_pipe, "_request_pipeline", pipeline)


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
    events: list[_observability.IPCEvent], category: str | None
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

    with _observability.capture_events() as events:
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

    with _observability.capture_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, None)
    [(_handle, written, _overlapped)] = file_fake.overlapped_writes
    assert written == payload, "the reply was split or truncated across writes"


def test_pending_reply_write_uses_the_reply_budget(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending write is awaited under the fresh reply deadline."""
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

    with _observability.capture_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, None)
    [(_handles, _wait_all, wait_ms)] = event_fake.waits
    reply_budget_ms = int(named_pipe.REPLY_TIMEOUT_SECONDS * 1000)
    assert 0 < wait_ms <= reply_budget_ms, """
    the write wait did not use the reply budget"""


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

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    [timed_out] = _worker_events(events, "timeout")
    assert timed_out.error_category == "ReplyTimeout", "wrong reply timeout category"
    _assert_bounded(timed_out)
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

    The kernel holds the probe buffer and overlapped structure until the
    operation settles, so an unexpected wait failure must not skip the drain
    on its way out. The wait's own error stays the one the caller sees.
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


def test_a_reply_is_still_delivered_after_the_request_budget_is_spent(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler that overruns the request budget still gets its reply out.

    Reply delivery is decoupled from the request deadline, so a slow handler
    whose answer the client is still waiting for is delivered rather than
    silently withheld. Only the reply's own budget and a shutdown can refuse
    it now.
    """
    file_fake, _pipe_fake = patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite()],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        )
    )
    state = build_state()
    handle = object()
    clock = _FakeClock(1000.0)
    handled: list[bytes] = []

    def pipeline(_outer: object, raw: bytes, _transport: str) -> _RequestResult:
        """Handle the request, then step the clock past the request deadline."""
        handled.append(raw)
        clock.now += state.outer.timeout + 1.0
        return _RequestResult(response_bytes=b"reply", correlation_id=None)

    monkeypatch.setattr(named_pipe, "_request_pipeline", pipeline)
    _patch_request(monkeypatch, state)
    state._clock = clock
    monkeypatch.setattr(
        named_pipe,
        "compute_deadline",
        lambda timeout, **_kwargs: deadline.compute_deadline(timeout, clock=clock),
    )

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    assert handled == [b"request"], "the handler was skipped"
    _assert_single_completion(events, None)
    assert [(h, payload) for h, payload, _ in file_fake.overlapped_writes] == [
        (handle, b"reply")
    ], "a slow handler's reply was withheld"
    assert closed_pipe_handles(file_fake) == [handle], "the client handle leaked"
    assert slot.released, "the permit was not released"


def test_reply_delivery_shutdown_is_reported_as_stopped(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop during delivery completes the worker without a timeout."""
    patch_win32(
        FakeWin32File(writes=[ScriptedWrite(status=ERROR_IO_PENDING)]),
        win32event=FakeWin32Event([FakeWin32Event.WAIT_OBJECT_0 + 1]),
    )
    state = build_state()
    state.stop_event.set()
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    _assert_single_completion(events, "ServerStopped")
    assert not _worker_events(events, "timeout"), "shutdown was reported as a timeout"


def test_unexpected_client_data_leaves_the_reply_unconfirmed(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data after the reply is a protocol violation, not an acknowledgement."""
    patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite()],
            reads=[ScriptedRead(data=b"x")],
        )
    )
    state = build_state()
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, "PipeError")


def test_no_reply_is_written_or_confirmed_without_a_response(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that owes no reply performs neither pipe operation."""
    file_fake, _pipe_fake = patch_win32(FakeWin32File())
    state = build_state()
    _answer_with(monkeypatch, None)
    _patch_request(monkeypatch, state)

    with _observability.capture_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, None)
    assert not file_fake.overlapped_writes, "a reply was written without a response"
    assert not file_fake.read_calls, "the peer was probed without a response"


@pytest.mark.parametrize(
    "winerror",
    [
        pytest.param(ERROR_BROKEN_PIPE, id="broken-pipe"),
        pytest.param(ERROR_NO_DATA, id="no-data"),
    ],
)
def test_reply_write_disconnect_codes_stay_quiet(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
) -> None:
    """A client that left before its reply is reported without an error log."""
    caplog.set_level("DEBUG", logger="cmd_mox.ipc.named_pipe")
    patch_win32(FakeWin32File(writes=[ScriptedWrite(error=FakeWinError(winerror))]))
    state = build_state()
    _answer_with(monkeypatch, b"reply")
    _patch_request(monkeypatch, state)

    with _observability.capture_events() as events:
        _run_worker(state, object())

    _assert_single_completion(events, _DISCONNECT_CATEGORIES[winerror])
    _assert_no_error_log(caplog)


def test_reply_gets_a_fresh_deadline_regardless_of_read_cost(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow request read does not starve the reply of its own budget.

    Delivery is anchored to :data:`named_pipe.REPLY_TIMEOUT_SECONDS` measured
    from the handler's return, not to whatever remains of the request deadline.
    The read spends 1.5 s of a 2 s request budget; a reply sharing that budget
    would wait 500 ms, whereas one with a fresh budget waits the full
    ``REPLY_TIMEOUT_SECONDS``.
    """
    now = [100.0]
    event_fake = FakeWin32Event()
    patch_win32(
        FakeWin32File(
            writes=[ScriptedWrite(status=ERROR_IO_PENDING)],
            reads=[ScriptedRead(error=FakeWinError(ERROR_BROKEN_PIPE))],
        ),
        win32event=event_fake,
    )
    state = build_state(outer_timeout=2.0)
    # The transport reads its own clock, so point it at the scripted timeline.
    state._clock = lambda: now[0]
    _answer_with(monkeypatch, b"reply")
    monkeypatch.setattr(
        named_pipe,
        "compute_deadline",
        lambda timeout, **_kwargs: now[0] + timeout,
    )
    _patch_request(monkeypatch, state)
    # The stubbed read spends most of the request budget before it returns.
    now[0] += 1.5

    _run_worker(state, object())

    reply_budget_ms = int(named_pipe.REPLY_TIMEOUT_SECONDS * 1000)
    [(_handles, _wait_all, wait_ms)] = event_fake.waits
    assert wait_ms == reply_budget_ms, "the reply did not start a fresh reply budget"


def test_a_capped_reply_wait_rechecks_the_deadline_before_cancelling() -> None:
    """A finite-wait cap expiring re-waits while the deadline still has budget.

    A budget beyond the Win32 finite-wait cap is waited in capped slices, so a
    slice timeout is not the deadline. Cancelling the pending write there would
    abandon a reply with most of the connection budget left.
    """
    backend = types.SimpleNamespace(
        WAIT_OBJECT_0=FakeWin32Event.WAIT_OBJECT_0,
        WAIT_TIMEOUT=FakeWin32Event.WAIT_TIMEOUT,
    )
    results = iter([FakeWin32Event.WAIT_TIMEOUT, FakeWin32Event.WAIT_OBJECT_0])
    waits: list[int] = []

    def wait(_handles: object, timeout_ms: int) -> int:
        """Record the asked-for wait and return the next scripted result."""
        waits.append(timeout_ms)
        return next(results)

    completes: list[tuple[object, object]] = []

    def run(operation: cabc.Callable[[object], tuple[int, object]]) -> int:
        """Drive the shared helper's wait with the scripted results."""
        overlapped = object()
        status, _ = operation(overlapped)
        session = _overlapped_io.PipeIoSession(
            backend=typ.cast("named_pipe.NamedPipeBackend", backend), wait=wait
        )
        _overlapped_io._await_completion(
            session,
            _overlapped_io._InFlight(object(), overlapped, object()),
            time.monotonic() + 1e9,
        )
        completes.append((overlapped, status))
        return 0

    run(lambda _overlapped: (ERROR_IO_PENDING, None))

    assert waits == [deadline.MAX_FINITE_WAIT_MS] * 2, (
        "the capped slices did not use the largest finite wait"
    )


@pytest.mark.parametrize(
    ("finish_offset", "delivered"),
    [
        pytest.param(4.5, True, id="before-expiry"),
        pytest.param(5.0, False, id="at-expiry"),
        pytest.param(5.5, False, id="after-expiry"),
    ],
)
def test_reply_wait_accepts_a_completion_only_inside_the_budget(  # ruff: ignore[complex-structure] - one test exercises the delivered and expired branches against one scripted backend
    finish_offset: float, *, delivered: bool
) -> None:
    """A completion at or past the deadline is cancelled and reported expired."""
    started = time.monotonic()
    clock = _FakeClock(started)
    cancels: list[tuple[object, object]] = []

    class _Backend:
        """Minimal backend whose pending write is settled by the scripted wait."""

        WAIT_OBJECT_0 = FakeWin32Event.WAIT_OBJECT_0
        WAIT_TIMEOUT = FakeWin32Event.WAIT_TIMEOUT
        error = FakeWinError

        def create_overlapped(self) -> tuple[object, object]:
            """Hand back a distinguishable operation and event."""
            return "overlapped", "event"

        def write_file(
            self, handle: object, payload: bytes, overlapped: object
        ) -> tuple[int, object]:
            """Report the write as pending so the wait decides the outcome."""
            return ERROR_IO_PENDING, overlapped

        def wait(self, _handles: object, _wait_ms: int) -> int:
            """Finish the operation at the parameterized moment."""
            clock.now = started + finish_offset
            return FakeWin32Event.WAIT_OBJECT_0

        def cancel_io(self, handle: object, overlapped: object) -> None:
            """Record the cancellation that a late completion triggers."""
            cancels.append((handle, overlapped))

        def allocate_read_buffer(self, size: int) -> bytearray:
            """Return a zeroed probe buffer of the requested size."""
            return bytearray(size)

        def read_file(
            self, handle: object, buffer: object, overlapped: object
        ) -> tuple[int, object]:
            """Report the peer closed so a completed reply is confirmed."""
            del handle, buffer, overlapped
            raise FakeWinError(ERROR_NO_DATA)

        def get_overlapped_result(self, handle: object, overlapped: object) -> int:
            """Report the bytes the settled write transferred."""
            del handle, overlapped
            return len(b"reply")

        def close_handle(self, _handle: object) -> None:
            """Discard the event handle."""

    backend = _Backend()
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        clock=clock,
    )

    if delivered:
        assert delivery.deliver("handle", b"reply", started + 5.0) is True, (
            "an in-budget reply was not confirmed"
        )
        assert not cancels, "an in-budget completion was cancelled"
    else:
        with pytest.raises(_named_pipe_reply.ReplyTimeoutError):
            delivery.deliver("handle", b"reply", started + 5.0)
        assert cancels == [("handle", "overlapped")], (
            "the late completion was not cancelled and drained"
        )


@dc.dataclass(frozen=True, slots=True)
class _ReplyTiming:
    """Scripted completion moments, in seconds after the connection starts."""

    write: float
    read: float
    setup: float | None = None


class _SynchronousReplyBackend:
    """Backend whose write and probe read complete synchronously."""

    WAIT_OBJECT_0 = FakeWin32Event.WAIT_OBJECT_0
    WAIT_TIMEOUT = FakeWin32Event.WAIT_TIMEOUT
    error = FakeWinError

    def __init__(self, clock: _FakeClock, started: float, timing: _ReplyTiming) -> None:
        """Keep the clock and the scripted completion moments."""
        self._clock = clock
        self._started = started
        self._timing = timing
        self.writes = 0

    def create_overlapped(self) -> tuple[object, object]:
        """Return an overlapped structure, optionally spending the budget."""
        if self._timing.setup is not None:
            self._clock.now = self._started + self._timing.setup
        return object(), object()

    def write_file(
        self, handle: object, payload: bytes, overlapped: object
    ) -> tuple[int, object]:
        """Complete the write synchronously at its scripted moment."""
        del handle, payload
        self.writes += 1
        self._clock.now = self._started + self._timing.write
        return 0, overlapped

    def read_file(
        self, handle: object, buffer: object, overlapped: object
    ) -> tuple[int, object]:
        """Report the peer closed, at the probe read's scripted moment."""
        del handle, buffer, overlapped
        self._clock.now = self._started + self._timing.read
        raise FakeWinError(ERROR_NO_DATA)

    def get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Report the bytes the completed write transferred."""
        del handle, overlapped
        return len(b"reply")

    def close_handle(self, handle: object) -> None:
        """Discard the event handle."""

    def allocate_read_buffer(self, size: int) -> bytearray:
        """Return the probe buffer."""
        return bytearray(size)


@pytest.mark.parametrize(
    ("write_offset", "read_offset", "confirmed"),
    [
        pytest.param(4.5, 4.6, True, id="before-expiry"),
        pytest.param(5.0, 5.0, False, id="at-expiry"),
        pytest.param(5.5, 5.6, False, id="after-expiry"),
        pytest.param(1.0, 5.5, False, id="late-peer-close"),
    ],
)
def test_synchronous_reply_needs_budget_for_completion_and_confirmation(
    write_offset: float,
    read_offset: float,
    *,
    confirmed: bool,
) -> None:
    """A synchronous write or peer close past the deadline is a timeout."""
    started = time.monotonic()
    clock = _FakeClock(started)
    backend = _SynchronousReplyBackend(
        clock, started, _ReplyTiming(write_offset, read_offset)
    )
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        wait=lambda *_args: pytest.fail("a synchronous operation must not wait"),
        clock=clock,
    )

    if confirmed:
        assert delivery.deliver(object(), b"reply", started + 5.0) is True, (
            "an in-budget synchronous reply was not confirmed"
        )
    else:
        with pytest.raises(_named_pipe_reply.ReplyTimeoutError):
            delivery.deliver(object(), b"reply", started + 5.0)


def test_reply_setup_expiry_refuses_to_issue_the_write() -> None:
    """A budget spent while preparing the write stops it before any I/O."""
    started = time.monotonic()
    clock = _FakeClock(started)
    backend = _SynchronousReplyBackend(
        clock, started, _ReplyTiming(5.6, 5.7, setup=5.5)
    )
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        wait=lambda *_args: pytest.fail("a synchronous operation must not wait"),
        clock=clock,
    )

    with pytest.raises(_named_pipe_reply.ReplyTimeoutError):
        delivery.deliver(object(), b"reply", started + 5.0)

    assert backend.writes == 0, "the write was issued without budget"
