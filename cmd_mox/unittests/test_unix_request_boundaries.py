"""Unix request delivery and bounded server diagnostics."""

from __future__ import annotations

import errno
import logging
import socketserver
import typing as typ
from unittest import mock

import pytest

from cmd_mox.ipc import IPCServer, _observability, server
from cmd_mox.ipc._connection_events import ConnectionReport

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("failure", "outcome", "category", "message"),
    [
        (
            TimeoutError(),
            "receive_timeout",
            "timeout",
            "IPC connection timed out while receiving request",
        ),
        (
            ConnectionResetError(),
            "receive_closed",
            "peer_closed",
            "IPC connection closed while receiving request",
        ),
        (
            server.MessageTooLargeError(received=42, limit=30),
            "read_size_rejected",
            "MessageTooLargeError",
            "IPC request rejected for exceeding the size limit",
        ),
    ],
)
def test_read_failures(
    failure: Exception,
    outcome: str,
    category: str,
    message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failed reads report only bounded metadata and never produce a reply."""
    handler = mock.Mock()
    handler._read_request_payload.side_effect = failure
    with (
        mock.patch.object(server, "_emit_connection_outcome") as report,
        caplog.at_level(logging.INFO),
    ):
        assert server._read_request_or_report(handler, 12.0) is None, (
            "Reply after read failure"
        )
    [event] = report.call_args.args
    assert event.outcome == outcome, "Wrong read outcome"
    assert event.error_category == category, "Wrong read category"
    assert event.started == pytest.approx(12.0), "Read timing lost"
    assert event.message_size == (42 if outcome == "read_size_rejected" else None), (
        "Wrong byte count"
    )
    assert caplog.messages == [message], "Read diagnostic changed"


@pytest.mark.parametrize(
    ("failure", "category", "level", "message"),
    [
        (
            TimeoutError(),
            "timeout",
            logging.INFO,
            "IPC connection timed out while replying",
        ),
        (
            BrokenPipeError(errno.EPIPE, "private"),
            "peer_closed",
            logging.DEBUG,
            "IPC client disconnected before reply was written",
        ),
        (
            PermissionError("private"),
            "transport_error",
            logging.ERROR,
            "IPC reply write failed",
        ),
    ],
)
def test_reply_failures(
    failure: OSError,
    category: str,
    level: int,
    message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reply drops carry the validated identifier and a fixed diagnostic."""
    handler = mock.Mock(_connection_deadline=5.0, _clock=lambda: 4.0)
    handler.wfile.write.side_effect = failure
    with (
        mock.patch.object(server, "_emit_connection_outcome") as report,
        caplog.at_level(logging.DEBUG, logger=server.__name__),
    ):
        server._deliver_reply(handler, b"body", "id", 3.0)
    [event] = report.call_args.args
    assert event.outcome == "response_dropped", "Dropped reply not reported"
    assert event.error_category == category, "Wrong reply category"
    assert event.correlation_id == "id", "Lost reply identifier"
    assert event.started == pytest.approx(3.0), "Reply timing lost"
    assert caplog.record_tuples == [(server.__name__, level, message)], (
        "Unsafe reply log"
    )


def test_reply_uses_one_deadline() -> None:
    """Deduct write time from the remaining flush budget."""
    handler = mock.Mock(
        _connection_deadline=10.0, _clock=mock.Mock(side_effect=[7.0, 8.0])
    )
    server._deliver_reply(handler, b"response", "id", 5.0)
    assert handler.request.settimeout.call_args_list == [
        mock.call(3.0),
        mock.call(2.0),
    ], "Flush renewed the budget"
    handler.wfile.write.assert_called_once_with(b"response")
    handler.wfile.flush.assert_called_once_with()


def test_handler_handoff() -> None:
    """Only a nonempty response reaches the writer, with the original start time."""
    handler = mock.Mock()
    handler._read_request_payload.return_value = b"request"
    with (
        mock.patch.object(server, "_request_pipeline") as dispatch,
        mock.patch.object(server, "_deliver_reply") as deliver,
        mock.patch.object(server, "_emit_connection_outcome") as report,
        mock.patch.object(server, "time") as clock,
    ):
        clock.perf_counter.return_value = 4.0
        dispatch.return_value = mock.Mock(response_bytes=b"reply", correlation_id="id")
        server._IPCHandler.handle(handler)
        dispatch.assert_called_once_with(handler.server.outer, b"request", "unix")
        deliver.assert_called_once_with(handler, b"reply", "id", 4.0)
        dispatch.return_value.response_bytes = None
        server._IPCHandler.handle(handler)
        report.assert_called_once_with(
            ConnectionReport("receive_closed", "peer_closed", 4.0, "id")
        )
        deliver.assert_called_once()


def test_read_budget() -> None:
    """Bind the read limit and clock at setup before reading the socket."""
    handler = mock.Mock(
        spec=server._IPCHandler, server=mock.Mock(), request=mock.Mock()
    )
    handler.server.outer.timeout = 3.0
    with (
        mock.patch.object(socketserver.StreamRequestHandler, "setup"),
        mock.patch.object(server, "time") as clock,
        mock.patch.object(server, "read_until_eof") as read,
    ):
        clock.monotonic.return_value = 2.0
        server._IPCHandler.setup(handler)
        server._IPCHandler._read_request_payload(handler)
        request, deadline, options = read.call_args.args
        assert request is handler.request, "Wrong socket"
        assert deadline == pytest.approx(5.0), "Wrong deadline"
        assert options.max_bytes == server.MAX_MESSAGE_SIZE, "Lost read limit"
        assert options.remaining_time(deadline) == pytest.approx(3.0), "Wrong clock"


def test_backend_creation(tmp_path: Path) -> None:
    """Bind the path and owner, set the polling interval and emit both cache records."""
    path = tmp_path / "socket"
    outer = IPCServer(path, accept_timeout=0.25)
    factory = mock.Mock(_cmd_mox_selection_mode="native")
    with (
        mock.patch.object(
            server,
            "_inner_server_cls_for_backend",
            return_value=(factory, "miss", "hit"),
        ),
        mock.patch.object(server.threading, "Thread") as thread,
        _observability.capture_ipc_events() as events,
    ):
        backend, worker = outer._create_backend()
    factory.assert_called_once_with(path, outer)
    thread.assert_called_once_with(
        target=backend.serve_forever, args=(0.25,), daemon=True
    )
    assert worker is thread.return_value, "Wrong worker"
    assert [(e.cache_name, e.cache_outcome, e.outcome) for e in events] == [
        ("unix_server_base", "hit", "selected"),
        ("inner_server_class", "miss", "cache_access"),
    ], "Backend cache records changed"
    path.touch()
    outer._post_stop_cleanup()
    assert not path.exists(), "Socket path left behind"


def test_error_categories() -> None:
    """Preserve bounded categories and retain an unknown backend error as cause."""
    assert server._connection_error_category(TimeoutError()) == "timeout", (
        "Wrong timeout category"
    )
    error = OSError()
    error.errno = errno.EPIPE
    assert server._connection_error_category(error) == "peer_closed", (
        "Lost disconnect errno"
    )
    unknown = LookupError("private")
    with pytest.raises(
        AssertionError, match=r"^Unexpected backend construction error type$"
    ) as caught:
        server._backend_error_category(unknown, "native")
    assert caught.value.__cause__ is unknown, "Unknown failure lost"


def test_backend_failure_and_cleanup(tmp_path: Path) -> None:
    """Keep cache metadata on construction failure and tolerate an unlink race."""
    path = tmp_path / "socket"
    outer = IPCServer(path)
    factory = mock.Mock(_cmd_mox_selection_mode="native", side_effect=OSError("busy"))
    with (
        mock.patch.object(
            server,
            "_inner_server_cls_for_backend",
            return_value=(factory, "hit", "miss"),
        ),
        _observability.capture_ipc_events() as events,
        pytest.raises(OSError, match="busy"),
    ):
        outer._create_backend()
    access, failure = events
    for event in (access, failure):
        assert event.transport == "unix", "Lost Unix transport"
        assert event.cache_name == "inner_server_class", "Wrong cache name"
        assert event.selection_mode == "native", "Lost selection mode"
    path.touch()
    with mock.patch.object(type(path), "unlink", side_effect=FileNotFoundError):
        outer._post_stop_cleanup()


def test_handler_passes_start_time_to_read() -> None:
    """Start the receive measurement before the first read."""
    handler = mock.Mock()
    handler._read_request_payload.side_effect = TimeoutError
    with (
        mock.patch.object(server, "time") as clock,
        mock.patch.object(server, "_emit_connection_outcome") as report,
    ):
        clock.perf_counter.return_value = 8.5
        server._IPCHandler.handle(handler)
    report.assert_called_once_with(ConnectionReport("receive_timeout", "timeout", 8.5))
