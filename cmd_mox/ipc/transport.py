"""Local IPC transport policy shared by servers, clients, and shim events."""

from __future__ import annotations

import typing as typ

from cmd_mox import _path_utils

from . import _observability

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from .client import _ConnectionContext
    from .named_pipe import CallbackNamedPipeServer
    from .server import CallbackIPCServer


type LocalTransport = _observability.Transport


def transport_for_host() -> LocalTransport:
    """Select the local IPC transport provided by this host.

    Returns
    -------
    LocalTransport
        ``"named_pipe"`` on Windows and ``"unix"`` on other hosts.
    """
    return "named_pipe" if _path_utils.IS_WINDOWS else "unix"


def server_class_for(
    transport: LocalTransport,
) -> type[CallbackIPCServer] | type[CallbackNamedPipeServer]:
    """Return the callback server class for a local transport.

    Parameters
    ----------
    transport : LocalTransport
        Explicit controller transport selection.

    Returns
    -------
    type[CallbackIPCServer] or type[CallbackNamedPipeServer]
        Server class for the selected local endpoint.

    Raises
    ------
    ValueError
        If the transport is not a supported local endpoint.
    """
    # Keep server imports deferred: client and server both use this policy.
    if transport == "unix":
        from .server import CallbackIPCServer

        return CallbackIPCServer
    if transport == "named_pipe":
        from .named_pipe import CallbackNamedPipeServer

        return CallbackNamedPipeServer
    msg = f"Unsupported local IPC transport: {transport}"
    raise ValueError(msg)


def send_request_for(
    transport: LocalTransport,
) -> cabc.Callable[[Path, bytes, _ConnectionContext], bytes]:
    """Return the request sender for a local transport.

    Parameters
    ----------
    transport : LocalTransport
        Explicit client transport selection.

    Returns
    -------
    Callable[[Path, bytes, _ConnectionContext], bytes]
        Function that sends one encoded request and returns the reply.

    Raises
    ------
    ValueError
        If the transport is not a supported local endpoint.
    """
    from . import client

    if transport == "unix":
        return client._send_unix_request
    if transport == "named_pipe":
        return client._send_pipe_request
    msg = f"Unsupported local IPC transport: {transport}"
    raise ValueError(msg)
