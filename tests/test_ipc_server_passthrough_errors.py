"""Socket-level tests for passthrough handler failures.

The callback test module already sits at CodeScene's cohesion threshold, so
this boundary-level case lives in its own module rather than being appended
there. It drives the same client and server helpers a generated shim uses.
"""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.environment import CMOX_IPC_SOCKET_ENV
from cmd_mox.ipc import (
    IPCHandlers,
    IPCServer,
    PassthroughResult,
    Response,
    _server_core,
    report_passthrough_result,
)
from tests.helpers.ipc_dispatch import dispatch_events

if typ.TYPE_CHECKING:
    from pathlib import Path


pytestmark = [pytest.mark.requires_unix_sockets]


def test_ipcserver_passthrough_handler_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A socket-level passthrough failure keeps the real exception class."""
    caplog.set_level("INFO", logger="cmd_mox.ipc._server_core")
    socket_path = tmp_path / "ipc.sock"

    def failing_handler(_result: PassthroughResult) -> Response:
        """Raise ValueError to exercise the passthrough failure path."""
        raise ValueError("boom")

    with IPCServer(
        socket_path,
        handlers=IPCHandlers(passthrough_handler=failing_handler),
    ):
        monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
        result = PassthroughResult(
            invocation_id="123",
            stdout="out",
            stderr="err",
            exit_code=0,
        )
        response = report_passthrough_result(result, timeout=1.0)

    assert response.exit_code == 1, "A failure must exit non-zero"
    assert response.stderr == "boom", "The message must reach the shim unchanged"
    assert not response.stdout, "A failure must not emit stdout"
    [event] = dispatch_events(caplog)
    assert event["kind"] == _server_core.KIND_PASSTHROUGH_RESULT, "Wrong kind"
    assert event["error_category"] == "ValueError", "Real exception class lost"
