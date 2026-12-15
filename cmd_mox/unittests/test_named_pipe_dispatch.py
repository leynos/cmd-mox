"""Request dispatch and reply-delivery tests for the named-pipe transport.

These tests assert the dispatch decisions, the shared request deadline, the
reply wiring, and the terminal worker events.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import threading
import time

import pytest

from cmd_mox.ipc import _observability, named_pipe
from cmd_mox.ipc._named_pipe_reply import ReplyTimeoutError
from cmd_mox.ipc._overlapped_io import OverlappedCancelled, PipeWriteError
from cmd_mox.ipc._server_core import _RequestResult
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


def _request_result(response_bytes: bytes | None) -> _RequestResult:
    """Build the pipeline result carrying *response_bytes*."""
    return _RequestResult(response_bytes=response_bytes, correlation_id=None)


def _patch_reply_timeout(
    state: object, monkeypatch: pytest.MonkeyPatch, *, stopped: bool = False
) -> None:
    """Make the read and dispatch succeed, then fail reply delivery.

    ``stopped`` selects the cause the delivery records: an expired reply
    deadline (the default) or a server shutdown.
    """
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    def fail_delivery(*_args: object) -> bool:
        """Simulate reply delivery cancelled by the selected cause."""
        raise ReplyTimeoutError(stopped=stopped)

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)


def test_dispatch_request_forwards_the_request_and_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline and delivery receive the request's exact identities."""
    state = build_state()
    handle = object()
    raw = b"raw"
    pipeline_calls: list[tuple[object, object, object]] = []

    def pipeline(outer: object, request: object, transport: object) -> _RequestResult:
        """Record the pipeline call and return a reply to deliver."""
        pipeline_calls.append((outer, request, transport))
        return _request_result(b"reply")

    monkeypatch.setattr(named_pipe, "_request_pipeline", pipeline)
    delivery_calls: list[tuple[object, object]] = []

    def deliver(delivered_handle: object, payload: object) -> bool:
        """Record the delivery and confirm it."""
        delivery_calls.append((delivered_handle, payload))
        return True

    monkeypatch.setattr(state, "_deliver_reply", deliver)

    assert state._dispatch_request(handle, raw) is None, "delivery failed"

    [(outer, request, transport)] = pipeline_calls
    assert outer is state.outer, "the pipeline received another server"
    assert request is raw, "the pipeline received other request bytes"
    assert transport == "named_pipe", "the pipeline transport label changed"
    assert delivery_calls == [(handle, b"reply")], (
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

    assert state._dispatch_request(object(), None) is None, (
        "a missing request was answered"
    )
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
    assert state._dispatch_request(object(), b"raw") is None, (
        "a response was not delivered"
    )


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

    assert state._dispatch_request(object(), b"raw") == "PipeError", (
        "the unconfirmed delivery category changed"
    )


def test_dispatch_request_delivers_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty response is still a response and must be delivered."""
    state = build_state()
    handle = object()
    monkeypatch.setattr(
        named_pipe,
        "_request_pipeline",
        lambda *_args: _request_result(b""),
    )
    deliveries: list[tuple[object, object]] = []

    def deliver(delivered_handle: object, payload: object) -> bool:
        """Record the delivery of the empty response."""
        deliveries.append((delivered_handle, payload))
        return True

    monkeypatch.setattr(state, "_deliver_reply", deliver)

    assert state._dispatch_request(handle, b"raw") is None, (
        "an empty response was treated as no response"
    )

    assert deliveries == [(handle, b"")], "an empty response was treated as no response"


def test_deliver_reply_injects_the_transport_collaborators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reply delivery receives the backend, stop handle, and clock."""
    state = build_state()
    handle = object()
    records: list[tuple[object, ...]] = []
    computed: list[tuple[float, object]] = []

    class RecordingDelivery:
        """Stand-in for :class:`ReplyDelivery` that records its wiring."""

        def __init__(
            self,
            backend: object,
            *,
            stop_handle: object,
            clock: object,
        ) -> None:
            """Record the collaborators the transport injected."""
            records.append(("init", backend, stop_handle, clock))

        def deliver(self, target: object, payload: object, budget: object) -> bool:
            """Record the delivery and confirm it."""
            records.append(("deliver", target, payload, budget))
            return True

    monkeypatch.setattr(named_pipe, "ReplyDelivery", RecordingDelivery)

    def compute(timeout: float, *, clock: object = None) -> float:
        """Record the reply budget the transport derived."""
        computed.append((timeout, clock))
        return 77.0

    monkeypatch.setattr(named_pipe, "compute_deadline", compute)

    assert state._deliver_reply(handle, b"payload") is True, (
        "the delivery did not confirm"
    )

    init = records[0]
    assert init[0] == "init", "the delivery was not constructed"
    assert init[1] is state._backend, "the delivery used another backend"
    assert init[2] == state._win32_stop_handle, "the delivery lost the stop handle"
    assert init[3] is state._clock, "the delivery used another clock"
    assert records[1] == ("deliver", handle, b"payload", 77.0), (
        "the delivery did not use the fresh reply budget"
    )
    assert computed == [(named_pipe.REPLY_TIMEOUT_SECONDS, state._clock)], (
        "the reply budget did not start from the reply timeout"
    )


def test_reply_timeout_event_distinguishes_stop_from_deadline() -> None:
    """A reply timeout is a shutdown completion or a deadline timeout."""
    state = build_state()
    started = time.perf_counter()

    expired = state._reply_timeout_event(ReplyTimeoutError(stopped=False), started)

    assert expired.outcome == "timeout", "an expired reply was misreported"
    assert expired.error_category == "ReplyTimeout", "wrong reply timeout category"
    assert expired.duration_ms is None, "a timeout must not report a duration"

    stopped = state._reply_timeout_event(ReplyTimeoutError(stopped=True), started)

    assert stopped.outcome == "completed", "a shutdown was misreported"
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"
    assert stopped.duration_ms is not None, "the shutdown completion lost its duration"
    assert stopped.duration_ms >= 0, "the completion duration was negative"


def test_cancellation_event_distinguishes_timeout_from_shutdown() -> None:
    """A cancelled read is a deadline timeout or a shutdown completion."""
    state = build_state()
    started = time.perf_counter()

    timed_out = state._cancellation_event(OverlappedCancelled(timed_out=True), started)

    assert timed_out.outcome == "timeout", "a read timeout was misreported"
    assert timed_out.error_category == "ReadTimeout", "wrong read timeout category"
    assert timed_out.duration_ms is None, "a timeout must not report a duration"

    stopped = state._cancellation_event(OverlappedCancelled(timed_out=False), started)

    assert stopped.outcome == "completed", "a shutdown was misreported"
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"
    assert stopped.duration_ms is not None, "the shutdown completion lost its duration"


def test_serve_one_request_reads_with_the_server_deadline(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request read uses a deadline derived from the server timeout.

    Dispatch no longer receives that deadline: the reply has its own budget.
    """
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
    dispatches: list[tuple[object, object]] = []

    def dispatch(dispatch_handle: object, raw: object) -> str:
        """Record the dispatch and report an unconfirmed delivery."""
        dispatches.append((dispatch_handle, raw))
        return "PipeError"

    monkeypatch.setattr(state, "_dispatch_request", dispatch)

    with _observability.capture_events() as events:
        state._serve_one_request(handle, time.perf_counter())

    assert computed == [2.5], "the deadline did not use the server timeout"
    assert reads == [(handle, deadline)], "the read used another deadline"
    assert dispatches == [(handle, b"raw")], "dispatch lost the request"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "PipeError", "the dispatch result was dropped"
    assert completed.duration_ms is not None, "the completion lost its duration"


def test_serve_one_request_reports_a_short_reply_write(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A short reply write is reported as a PipeError, not left unrecorded.

    ``PipeWriteError`` is a ``RuntimeError``, not a Win32 error, so without an
    explicit clause it would escape the worker and leave its ``admitted`` event
    with no terminal event.
    """
    caplog.set_level(logging.DEBUG, logger="cmd_mox.ipc.named_pipe")
    patch_win32()
    state = build_state()
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe, "_request_pipeline", lambda *_args: _request_result(b"reply")
    )

    def short_write(*_args: object, **_kwargs: object) -> bool:
        """Simulate a write that transferred fewer bytes than the payload."""
        raise PipeWriteError(written=1, expected=5)

    monkeypatch.setattr(state, "_deliver_reply", short_write)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "PipeError", "a short write was misreported"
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
    _patch_reply_timeout(state, monkeypatch)

    with _observability.capture_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [timed_out] = _worker_events(events, "timeout")
    assert timed_out.error_category == "ReplyTimeout", "wrong reply timeout category"
    assert caplog.records == [], "a reply timeout was logged as a failure"


def test_serve_one_request_attributes_a_reply_timeout_to_shutdown(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply interrupted by shutdown completes rather than timing out."""
    patch_win32()
    state = build_state()
    state.stop_event.set()
    _patch_reply_timeout(state, monkeypatch, stopped=True)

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


@dc.dataclass(slots=True, frozen=True)
class _ReplyFailureCase:
    """One reply failure code and its expected worker category."""

    winerror: int
    category: str


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _ReplyFailureCase(named_pipe.ERROR_BROKEN_PIPE, "BrokenPipe"),
            id="broken-pipe",
        ),
        pytest.param(
            _ReplyFailureCase(named_pipe.ERROR_NO_DATA, "NoData"),
            id="no-data",
        ),
    ],
)
def test_serve_one_request_reports_a_reply_failure_without_logging(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: _ReplyFailureCase,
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
        raise FakeWinError(case.winerror)

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)
    handle = object()

    with _observability.capture_events() as events:
        slot = _run_worker(state, handle)

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == case.category, "wrong reply failure category"
    assert completed.duration_ms is not None, "the failure lost its duration"
    _assert_bounded(completed)
    assert caplog.records == [], "a client disconnect was logged as a failure"
    assert slot.released, "the permit was not released"
    assert pipe_fake.disconnected == [handle], "the client was not disconnected"
    assert closed_pipe_handles(file_fake) == [handle], "the handle was not closed"
