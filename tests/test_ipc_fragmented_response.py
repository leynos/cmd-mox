"""Exercise the IPC client against a slow Unix socket peer."""

from __future__ import annotations

import os
import socket
import threading
import time
import typing as typ

import pytest

from cmd_mox.environment import CMOX_IPC_SOCKET_ENV
from cmd_mox.ipc import Invocation
from cmd_mox.ipc.client import (
    RetryConfig,
    invoke_server,
)

if typ.TYPE_CHECKING:
    import pathlib


@pytest.mark.skipif(os.name == "nt", reason="Unix socket deadline behaviour")
def test_invoke_server_bounds_fragmented_response_to_one_deadline(
    monkeypatch: pytest.MonkeyPatch, short_unix_socket_path: pathlib.Path
) -> None:
    """Slow response chunks cannot renew the Unix client's I/O budget."""
    socket_path = short_unix_socket_path
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(1)
    accepted = threading.Event()
    release = threading.Event()

    def serve() -> None:
        """Receive the request and stream a response in delayed fragments."""
        try:
            connection, _address = listener.accept()
            with connection:
                while connection.recv(64 * 1024):
                    pass
                accepted.set()
                for chunk in (
                    b'{"stdout":',
                    b'"slow"',
                    b',"stderr":""',
                    b',"exit_code":0,"env":{}}',
                ):
                    if release.wait(0.05):
                        return
                    connection.sendall(chunk)
        except OSError:
            # The client closes its side when its shared deadline expires.
            pass

    server_thread = threading.Thread(target=serve, daemon=True)
    server_thread.start()
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    invocation = Invocation(command="cmd", args=[], stdin="", env={})
    started = time.monotonic()

    try:
        with pytest.raises(TimeoutError):
            invoke_server(
                invocation,
                timeout=0.12,
                retry_config=RetryConfig(attempts=1, backoff=0.0, jitter=0.0),
            )

        elapsed = time.monotonic() - started
        assert accepted.wait(1.0), "Unix peer did not receive the request"
        assert elapsed < 0.8, "Client response read exceeded its single deadline"
    finally:
        release.set()
        listener.close()
        server_thread.join(timeout=1.0)

    assert not server_thread.is_alive(), "Unix response peer did not stop"
