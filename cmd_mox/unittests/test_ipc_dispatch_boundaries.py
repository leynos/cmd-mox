"""Transport-neutral request metadata, callbacks and lifecycle limits."""

from __future__ import annotations

import logging
import typing as typ
from unittest import mock

import pytest

from cmd_mox import EnvironmentManager
from cmd_mox.ipc import (
    CallbackIPCServer,
    Invocation,
    IPCServer,
    PassthroughResult,
    Response,
    _dispatch,
    _lifecycle,
    _observability,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"{", "IPC received malformed JSON"),
        (b"[]", "IPC payload is not a mapping"),
        (b'{"kind":"private"}', "Unknown IPC payload kind"),
    ],
)
def test_parse_diagnostics(
    raw: bytes, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Malformed input gets a single fixed diagnostic without payload data."""
    _dispatch._parse_payload(raw)
    assert caplog.messages == [message], "Unsafe or missing diagnostic"


def test_rejection_dimensions(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Field failures retain correlation and transport in the dispatch record."""
    server = IPCServer(tmp_path / "socket")
    with caplog.at_level(logging.INFO), _observability.capture_ipc_events() as events:
        result = _dispatch._request_pipeline(
            server, b'{"kind":"invocation","correlation_id":"id"}', "unix"
        )
    [event] = events
    assert result.correlation_id == "id", "Lost reply identifier"
    assert event.correlation_id == "id", "Lost dispatch identifier"
    assert event.transport == "unix", "Lost rejection transport"
    assert event.error_category == "ValidationError", "Wrong failure category"
    assert caplog.messages == ["IPC dispatch outcome"], "Dispatch log changed"


def test_callback_arguments(tmp_path: Path) -> None:
    """Preserve callback identities, timeout overrides and the decoded model."""
    path = tmp_path / "server"
    handler, report = (
        mock.Mock(return_value=Response()),
        mock.Mock(return_value=Response()),
    )
    server = CallbackIPCServer(path, handler, report, timeout=3.0, accept_timeout=0.25)
    assert server.socket_path == path, "Socket path dropped"
    assert server.timeout == pytest.approx(3.0), "Timeout dropped"
    assert server.accept_timeout == pytest.approx(0.25), "Accept interval dropped"
    invocation = Invocation(command="echo", args=[], stdin="", env={})
    server.handle_invocation(invocation)
    handler.assert_called_once_with(invocation)
    raw = (
        b'{"kind":"passthrough-result","invocation_id":"id",'
        b'"stdout":"out","stderr":"err","exit_code":3}'
    )
    _dispatch._request_pipeline(server, raw)
    result = PassthroughResult(
        invocation_id="id", stdout="out", stderr="err", exit_code=3
    )
    report.assert_called_once_with(result)
    bare = IPCServer(path)
    assert bare.timeout == pytest.approx(5.0), "Default timeout changed"
    default = CallbackIPCServer(path, handler, report)
    assert default.timeout == pytest.approx(5.0), "Callback timeout changed"
    assert bare.handle_invocation(invocation).stdout == "echo", "Missing default echo"
    with pytest.raises(RuntimeError, match=r"^Unhandled passthrough result for id$"):
        bare.handle_passthrough_result(result)


def test_accept_interval_limits(tmp_path: Path) -> None:
    """Keep the largest representable interval and both derived defaults."""
    path = tmp_path / "socket"
    assert IPCServer(path).accept_timeout == pytest.approx(0.1), "Poll cap lost"
    assert IPCServer(path, timeout=0.5).accept_timeout == pytest.approx(0.05), (
        "Wrong poll fraction"
    )
    limit = _lifecycle.MAX_ACCEPT_TIMEOUT
    IPCServer(path, accept_timeout=limit)
    with pytest.raises(ValueError, match=r"^accept_timeout must be > 0 and finite$"):
        IPCServer(path, accept_timeout=0.0)
    with pytest.raises(ValueError, match="must not exceed") as caught:
        IPCServer(path, accept_timeout=limit + 1)
    assert str(caught.value) == (
        f"accept_timeout must not exceed {limit} seconds; "
        "the Unix accept loop's selector cannot represent a longer wait"
    ), "Lost selector limit diagnostic"


def test_backend_ownership(tmp_path: Path) -> None:
    """Export the timeout once, reject a second start and join only once."""
    server = IPCServer(tmp_path / "socket", timeout=2.5)
    backend, thread = mock.Mock(), mock.Mock()
    assert server._thread is None, "Thread unexpectedly initialized"
    assert server._server is None, "Backend unexpectedly initialized"
    with (
        mock.patch.object(server, "_prepare_backend_start"),
        mock.patch.object(server, "_create_backend", return_value=(backend, thread)),
        mock.patch.object(server, "_wait_until_ready"),
        mock.patch.object(server, "_stop_backend") as stop,
        mock.patch.object(server, "_post_stop_cleanup"),
        mock.patch.object(EnvironmentManager, "get_active_manager") as active,
    ):
        server.start()
        with pytest.raises(RuntimeError, match=r"^IPC server already started$"):
            server.start()
        server.stop()
        server.stop()
    active.return_value.export_ipc_environment.assert_called_once_with(timeout=2.5)
    stop.assert_called_once_with(backend)
    thread.join.assert_called_once_with(2.5)
    assert server._server is None, "Backend retained after stop"
    assert server._thread is None, "Thread retained after stop"
