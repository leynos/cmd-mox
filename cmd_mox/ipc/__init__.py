"""Public interface for IPC server/client helpers."""

from cmd_mox.domain import Invocation, PassthroughRequest, PassthroughResult, Response

from ._lifecycle import IPCHandlers
from .client import RetryConfig, invoke_server, report_passthrough_result
from .constants import (
    KIND_INVOCATION,
    KIND_PASSTHROUGH_RESULT,
    MESSAGE_KINDS,
)
from .named_pipe import CallbackNamedPipeServer, NamedPipeServer
from .server import CallbackIPCServer, IPCServer
from .transport import send_request_for, server_class_for, transport_for_host

__all__ = [
    "KIND_INVOCATION",
    "KIND_PASSTHROUGH_RESULT",
    "MESSAGE_KINDS",
    "CallbackIPCServer",
    "CallbackNamedPipeServer",
    "IPCHandlers",
    "IPCServer",
    "Invocation",
    "NamedPipeServer",
    "PassthroughRequest",
    "PassthroughResult",
    "Response",
    "RetryConfig",
    "invoke_server",
    "report_passthrough_result",
    "send_request_for",
    "server_class_for",
    "transport_for_host",
]
