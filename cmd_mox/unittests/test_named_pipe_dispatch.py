"""Request dispatch and reply-delivery tests for the named-pipe transport.

These tests assert the dispatch decisions, the shared request deadline, the
reply wiring, and the terminal worker events.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

from cmd_mox.ipc import _observability, named_pipe
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc._server_core import _RequestResult
from cmd_mox.ipc.windows import ERROR_BROKEN_PIPE, ERROR_NO_DATA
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
    _connection_events,
    _run_worker,
    _worker_events,
)

# ---------------------------------------------------------------------------
# Message-size bound
# ---------------------------------------------------------------------------


def _request_result(response_bytes: bytes | None) -> _RequestResult:
    """Build the pipeline result carrying *response_bytes*."""
    return _RequestResult(response_bytes=response_bytes, correlation_id=None)


def _patch_reply_timeout(state: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the read and dispatch succeed, then the reply delivery time out."""
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    def fail_delivery(*_args: object) -> bool:
        """Simulate reply delivery exhausting the shared budget."""
        raise TimeoutError

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)


def test_dispatch_stage_forwards_the_request_and_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline and delivery receive the request's exact identities."""
    state = build_state()
    handle = object()
    deadline = 42.0
    raw = b"raw"
    calls: list[tuple[object, ...]] = []

    def pipeline(outer: object, request: object, transport: object) -> _RequestResult:
        """Record the pipeline call and return a reply to deliver."""
        calls.append(("pipeline", outer, request, transport))
        return _request_result(b"reply")

    monkeypatch.setattr(named_pipe.serving, "_request_pipeline", pipeline)

    def deliver(target: object, payload: object, budget: object) -> bool:
        """Record the delivery and confirm it."""
        calls.append(("deliver", target, payload, budget))
        return True

    monkeypatch.setattr(state, "_deliver_reply", deliver)
    stage = named_pipe.serving.ServingStage(handle, deadline, time.perf_counter())

    result = named_pipe.serving._reply_stage_result(state, stage, raw)

    assert result.failure == "none", "a confirmed reply was misclassified"
    assert calls == [
        ("pipeline", state.outer, raw, "named_pipe"),
        ("deliver", handle, b"reply", deadline),
    ], "the pipeline and delivery received other identities"


def test_a_disconnected_peer_runs_no_pipeline(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer that disconnected before sending a request runs no pipeline."""
    patch_win32()
    state = build_state()
    pipeline_calls: list[object] = []

    def pipeline(*args: object) -> _RequestResult:
        """Record any pipeline call that should not happen."""
        pipeline_calls.append(args)
        return _request_result(b"reply")

    monkeypatch.setattr(named_pipe.serving, "_request_pipeline", pipeline)
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: None)
    monkeypatch.setattr(
        state,
        "_deliver_reply",
        lambda *_args: pytest.fail("a missing request was answered"),
    )

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    assert pipeline_calls == [], "a missing request reached the pipeline"
    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "receive_closed",
        "peer_closed",
    ), "a missing request was not reported as a peer close"


def test_dispatch_stage_skips_delivery_without_a_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipeline result with no response bytes owes no delivery."""
    state = build_state()
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(None),
    )
    monkeypatch.setattr(
        state,
        "_deliver_reply",
        lambda *_args: pytest.fail("an empty response was delivered"),
    )
    stage = named_pipe.serving.ServingStage(object(), 42.0, time.perf_counter())

    # The delivery stub fails the test if an empty response is delivered.
    result = named_pipe.serving._reply_stage_result(state, stage, b"raw")

    assert result.failure == "connection_failed", "a missing reply was misclassified"


def test_an_unconfirmed_delivery_is_a_dropped_reply(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that sends more data leaves delivery unconfirmed."""
    patch_win32()
    state = build_state()
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )
    monkeypatch.setattr(state, "_deliver_reply", lambda *_args: False)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "response_dropped",
        "transport_error",
    ), "the unconfirmed delivery category changed"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"


def test_dispatch_stage_delivers_an_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty response is still a response and must be delivered."""
    state = build_state()
    handle = object()
    deadline = 42.0
    monkeypatch.setattr(
        named_pipe.serving,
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
    stage = named_pipe.serving.ServingStage(handle, deadline, time.perf_counter())

    result = named_pipe.serving._reply_stage_result(state, stage, b"raw")

    assert result.failure == "none", "an empty response was treated as no response"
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


def test_reply_timeout_distinguishes_stop_from_deadline(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply timeout is a dropped reply, a shutdown completion otherwise."""
    patch_win32()
    state = build_state()
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    def fail_delivery(*_args: object) -> bool:
        """Simulate the reply budget expiring before delivery completes.

        Raises
        ------
        TimeoutError
            Always, at the reply boundary.
        """
        raise TimeoutError

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "response_dropped",
        "timeout",
    ), "an expired reply was misreported"
    [completed] = _worker_events(events, "completed")
    assert completed.duration_ms is not None, "the worker lost its duration"

    state.stop_event.set()
    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    assert not _connection_events(events), (
        "a shutdown was reported as a connection fate"
    )
    [stopped] = _worker_events(events, "completed")
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"
    assert stopped.duration_ms is not None, "the shutdown completion lost its duration"


def test_cancelled_read_distinguishes_timeout_from_shutdown(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled read is a connection timeout or a shutdown completion."""
    patch_win32()
    state = build_state()

    def cancel_read(_handle: object, _deadline: object) -> bytes:
        """Simulate a read cancelled because the deadline expired.

        Raises
        ------
        PipeReadCancelled
            Always, reporting a timeout.
        """
        raise PipeReadCancelled(timed_out=True)

    monkeypatch.setattr(state, "_read_request", cancel_read)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "receive_timeout",
        "timeout",
    ), "a read timeout was misreported"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"

    def stop_read(_handle: object, _deadline: object) -> bytes:
        """Simulate a read cancelled by a server stop.

        Raises
        ------
        PipeReadCancelled
            Always, reporting a shutdown.
        """
        raise PipeReadCancelled(timed_out=False)

    monkeypatch.setattr(state, "_read_request", stop_read)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    assert not _connection_events(events), (
        "a shutdown was reported as a connection fate"
    )
    [stopped] = _worker_events(events, "completed")
    assert stopped.error_category == "ServerStopped", "wrong shutdown category"


def test_a_base_exception_still_emits_one_terminal_worker_event(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler raising a BaseException still produces exactly one terminal event."""
    patch_win32()
    state = build_state()

    def read(*_args: object) -> bytes:
        """Simulate a handler that raises a non-``Exception`` control signal.

        Raises
        ------
        SystemExit
            Always, as a ``BaseException`` the pipeline does not convert.
        """
        raise SystemExit(1)

    monkeypatch.setattr(state, "_read_request", read)

    with _observability.capture_ipc_events() as events, pytest.raises(SystemExit):
        state._serve_one_request(object(), time.perf_counter())

    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"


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
    deliveries: list[tuple[object, object, object]] = []

    def deliver(
        delivered_handle: object, payload: object, delivered_deadline: object
    ) -> bool:
        """Record the delivery and report an unconfirmed reply."""
        deliveries.append((delivered_handle, payload, delivered_deadline))
        return False

    monkeypatch.setattr(state, "_deliver_reply", deliver)
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(handle, time.perf_counter())

    assert computed == [2.5], "the deadline did not use the server timeout"
    assert reads == [(handle, deadline)], "the read used another deadline"
    assert deliveries == [(handle, b"reply", deadline)], (
        "delivery lost the shared budget"
    )
    [connection] = _connection_events(events)
    assert connection.outcome == "response_dropped", (
        "the dropped reply was not reported"
    )
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"
    assert completed.duration_ms is not None, "the completion lost its duration"


def test_serve_one_request_reports_a_reply_timeout(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reply that outlives its budget becomes a dropped-reply event."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    patch_win32()
    state = build_state()
    _patch_reply_timeout(state, monkeypatch)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "response_dropped",
        "timeout",
    ), "wrong reply timeout category"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"
    assert caplog.records == [], "a reply timeout was logged as a failure"


def test_serve_one_request_attributes_a_reply_timeout_to_shutdown(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply interrupted by shutdown completes rather than timing out."""
    patch_win32()
    state = build_state()
    state.stop_event.set()
    _patch_reply_timeout(state, monkeypatch)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [completed] = _worker_events(events, "completed")
    assert completed.error_category == "ServerStopped", "wrong shutdown category"
    assert completed.duration_ms is not None, (
        "the shutdown completion lost its duration"
    )
    assert not _connection_events(events), (
        "a shutdown was reported as a connection fate"
    )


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
        raise FakeWinError(ERROR_BROKEN_PIPE)

    monkeypatch.setattr(state, "_read_request", fail_read)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "receive_closed",
        "peer_closed",
    ), "wrong disconnect category"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"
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

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())

    [record] = caplog.records
    assert record.levelno == logging.ERROR, "the handler failure level changed"
    assert record.getMessage() == "Named pipe handler failed", (
        "the handler failure diagnostic changed"
    )
    assert record.exc_info is not None, "the handler failure lost its exception"
    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "receive_closed",
        "transport_error",
    ), "wrong backend failure category"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"


@pytest.mark.parametrize(
    "winerror",
    [
        pytest.param(ERROR_BROKEN_PIPE, id="broken-pipe"),
        pytest.param(ERROR_NO_DATA, id="no-data"),
    ],
)
def test_serve_one_request_reports_a_reply_failure_without_logging(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
) -> None:
    """A reply lost to a disconnected client is bounded, quiet, and cleaned up."""
    caplog.set_level(logging.ERROR, logger="cmd_mox.ipc.named_pipe")
    file_fake, pipe_fake = patch_win32()
    state = build_state()
    state._client_slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
    monkeypatch.setattr(
        named_pipe.serving,
        "_request_pipeline",
        lambda *_args: _request_result(b"reply"),
    )

    def fail_delivery(*_args: object) -> bool:
        """Simulate the client disappearing while the reply is delivered."""
        raise FakeWinError(winerror)

    monkeypatch.setattr(state, "_deliver_reply", fail_delivery)
    handle = object()

    with _observability.capture_ipc_events() as events:
        slot = _run_worker(state, handle)

    [connection] = _connection_events(events)
    assert (connection.outcome, connection.error_category) == (
        "response_dropped",
        "peer_closed",
    ), "wrong reply failure category"
    [completed] = _worker_events(events, "completed")
    assert completed.error_category is None, "the worker reported a connection fate"
    assert completed.duration_ms is not None, "the failure lost its duration"
    _assert_bounded(completed)
    assert caplog.records == [], "a client disconnect was logged as a failure"
    assert slot.released, "the permit was not released"
    assert pipe_fake.disconnected == [handle], "the client was not disconnected"
    assert closed_pipe_handles(file_fake) == [handle], "the handle was not closed"
