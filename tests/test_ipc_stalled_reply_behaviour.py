"""Behavioural tests for a Unix reply the client never reads."""

from __future__ import annotations

import json
import socket
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

import pytest

from cmd_mox.ipc import _observability, wire
from cmd_mox.ipc._server_core import TimeoutConfig
from cmd_mox.ipc.models import Invocation, PassthroughResult, Response
from cmd_mox.ipc.server import CallbackIPCServer

pytestmark = [pytest.mark.requires_unix_sockets]

#: Per-connection budget used where a client deliberately stops reading.
_STALLED_BUDGET_SECONDS = 0.5


def _reject_passthrough(result: PassthroughResult) -> Response:
    """Fail a passthrough result; this test never issues one.

    Raises
    ------
    AssertionError
        Always, naming the unexpected invocation.
    """
    msg = f"unexpected passthrough result for {result.invocation_id}"
    raise AssertionError(msg)


def _wait_until(predicate: cabc.Callable[[], bool], *, timeout: float) -> bool:
    """Poll *predicate* until it holds or *timeout* elapses.

    Returns
    -------
    bool
        Whether the predicate held before the timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _invocation_frame(command: str) -> bytes:
    """Encode one invocation request envelope for a raw socket peer.

    Returns
    -------
    bytes
        The JSON envelope the server's parser accepts as an invocation.
    """
    invocation = Invocation(
        command=command,
        args=[],
        stdin="",
        env={},
        invocation_id=f"raw-{command}",
    )
    payload = wire.invocation_to_payload(invocation)
    payload["kind"] = "invocation"
    payload["correlation_id"] = f"raw-{command}"
    return json.dumps(payload).encode("utf-8")


def test_unix_server_drops_a_reply_the_client_never_reads(
    short_unix_socket_path: Path,
) -> None:
    """A client that stops reading cannot hold the reply past the budget.

    The handler still runs and commits its effect, but the reply write blocks
    on the full socket buffer. The connection budget expires, the pending
    write reports its timeout, and the server records a dropped reply rather
    than blocking the worker indefinitely.
    """
    handled: list[str] = []
    # Far larger than the socket buffers, so the write cannot complete while
    # the client refuses to read.
    payload = "x" * (4 * 1024 * 1024)

    def handler(invocation: Invocation) -> Response:
        """Record the invocation and answer with an unread payload."""
        handled.append(invocation.command)
        return Response(stdout=payload)

    with (
        _observability.capture_events() as events,
        CallbackIPCServer(
            short_unix_socket_path,
            handler,
            _reject_passthrough,
            timeouts=TimeoutConfig(timeout=_STALLED_BUDGET_SECONDS),
        ),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
    ):
        client.connect(str(short_unix_socket_path))
        client.sendall(_invocation_frame("stalled-write"))
        client.shutdown(socket.SHUT_WR)
        dropped = _wait_until(
            lambda: any(
                event.operation == "ipc.server.connection"
                and event.outcome == "response_dropped"
                and event.error_category == "TimeoutError"
                for event in events
            ),
            timeout=5.0,
        )

    assert handled == ["stalled-write"], "the handler did not commit its effect"
    assert dropped, "the server did not report the stalled reply write"
