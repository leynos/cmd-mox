"""Precise transport boundaries with deterministic clocks and fake sockets."""

from __future__ import annotations

import logging
import socketserver
import typing as typ
from unittest import mock

import pytest

from cmd_mox import _path_utils
from cmd_mox.ipc import (
    _client_events,
    _observability,
    json_utils,
    socket_utils,
    windows,
)
from cmd_mox.ipc import _named_pipe_limits as limits
from cmd_mox.ipc import _unix_server_base as unix

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_event_loggers_and_dimensions(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attribute retries and workers to their public transport loggers."""
    monkeypatch.setattr(_path_utils, "IS_WINDOWS", False)
    assert _client_events.client_transport() == "unix", "Incorrect Unix transport"
    monkeypatch.setattr(_path_utils, "IS_WINDOWS", True)
    assert _client_events.client_transport() == "named_pipe", "Incorrect pipe transport"
    with caplog.at_level(logging.INFO), _observability.capture_ipc_events() as events:
        _client_events.emit_connect_retry("unix", 2, OSError("secret"), "abc")
        limits.emit_worker_event(
            limits.WorkerEvent(outcome="completed", duration_ms=2.5, message_size=37)
        )
    retry, worker = events
    assert retry.outcome == "attempt_failed", "Retry outcome lost"
    assert retry.attempt == 3, "Retry attempts are one-based"
    assert retry.correlation_id == "abc", "Retry lost correlation"
    assert worker.message_size == 37, "Worker lost message size"
    assert worker.duration_ms == pytest.approx(2.5), "Worker lost timing"
    assert [r.name for r in caplog.records] == [
        "cmd_mox.ipc.client",
        "cmd_mox.ipc.named_pipe",
    ], "Transport logs misattributed"


def test_pipe_join_budget() -> None:
    """Stop joining at equality and pass only the remaining budget."""
    first, second = mock.Mock(), mock.Mock()
    clock = mock.Mock(side_effect=[8.5, 10.0])
    assert not limits.join_threads_before([first, second], 10.0, clock=clock), (
        "Joined after expiry"
    )
    first.join.assert_called_once_with(1.5)
    second.join.assert_not_called()
    assert limits.join_threads_before([second], 10.0, clock=lambda: 9.0), (
        "Skipped live budget"
    )
    cancelled = limits.PipeReadCancelled(timed_out=True)
    assert cancelled.timed_out is True, "Timeout marker dropped"
    assert str(cancelled) == "named pipe read cancelled", "Cancellation reason lost"


def test_socket_probe_and_cleanup(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Use an explicit stream socket and retain the unlink failure context."""
    path = tmp_path / "socket"
    path.touch()
    with mock.patch.object(socket_utils.socket, "socket") as factory:
        probe = factory.return_value
        assert socket_utils._try_socket_connection(str(path), 0.25), "Probe refused"
        probe.settimeout.assert_called_once_with(0.25)
        probe.connect.assert_called_once_with(str(path))
        probe.connect.side_effect = ConnectionRefusedError
        with mock.patch.object(
            type(path), "unlink", side_effect=PermissionError("busy")
        ):
            socket_utils.cleanup_stale_socket(path)
        expected = mock.call(
            socket_utils.socket.AF_UNIX, socket_utils.socket.SOCK_STREAM
        )
        assert factory.call_args_list == [expected, expected], "Unexpected socket type"
    assert caplog.messages == [f"Could not unlink stale socket {path}: busy"], (
        "Lost unlink details"
    )


def test_socket_backoff(tmp_path: Path) -> None:
    """Grow waits geometrically up to the cap without sleeping in the test."""
    with (
        mock.patch.object(socket_utils, "time") as clock,
        mock.patch.object(socket_utils, "_try_socket_connection") as probe,
    ):
        clock.monotonic.return_value = 4.0
        probe.side_effect = [False] * 13 + [True]
        socket_utils.wait_for_socket(tmp_path, 1.0)
        waits = [min(0.001 * 1.5**index, 0.1) for index in range(14)]
        assert [call.args[0] for call in probe.call_args_list] == [
            str(tmp_path)
        ] * 14, "Probe address changed"
        assert [call.args[1] for call in probe.call_args_list] == pytest.approx(
            waits
        ), "Probe backoff changed"
        assert [call.args[0] for call in clock.sleep.call_args_list] == pytest.approx(
            waits[:-1]
        ), "Sleep backoff changed"


@pytest.mark.parametrize("ticks", [[2.0, 3.0], [2.0, 2.5, 3.0]])
def test_socket_deadline_equality(tmp_path: Path, ticks: list[float]) -> None:
    """Never probe or sleep at the deadline, even after a failed probe."""
    with (
        mock.patch.object(socket_utils, "time") as clock,
        mock.patch.object(
            socket_utils, "_try_socket_connection", return_value=False
        ) as probe,
    ):
        clock.monotonic.side_effect = ticks
        with pytest.raises(RuntimeError, match="not accepting connections"):
            socket_utils.wait_for_socket(tmp_path, 1.0)
        clock.sleep.assert_not_called()
        assert probe.call_count == len(ticks) - 2, "Probe started at expiry"


def test_unavailable_socket_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Distinguish an unsupported platform from the Windows placeholder."""
    monkeypatch.setattr(_path_utils, "IS_WINDOWS", False)
    for name in ("ThreadingUnixStreamServer", "UnixStreamServer"):
        monkeypatch.delattr(socketserver, name, raising=False)
    assert unix._selection_mode(socketserver.BaseServer) == "compatibility", (
        "No native base exists"
    )
    with pytest.raises(
        RuntimeError,
        match=r"^Unix domain socket servers are not supported on this platform$",
    ):
        unix._resolve_unix_server_base()
    monkeypatch.setattr(_path_utils, "IS_WINDOWS", True)
    with pytest.raises(
        RuntimeError, match=r"^Unix domain socket servers are unavailable on Windows$"
    ):
        unix._resolve_unix_server_base()("address", socketserver.BaseRequestHandler)


def test_pipe_and_json_diagnostics(caplog: pytest.LogCaptureFixture) -> None:
    """Keep partial-read warnings and duplicate-key errors actionable."""
    assert (
        len(windows.derive_pipe_name("a")) == len(windows.WINDOWS_PIPE_PREFIX) + 32
    ), "Unexpected digest length"
    assert not windows._continue_reading(0), "Read past completion"
    assert not windows._continue_reading(1), "Read past unknown status"
    assert caplog.messages == [
        "Unexpected ReadFile status: 1; returning partial data"
    ], "Wrong status warning"
    with pytest.raises(json_utils.JSONParseError, match=r"^duplicate object key$"):
        json_utils.decode_json(b'{"a":1,"a":2}')
