"""Tests for the cmd_mox.ipc public interface."""

from __future__ import annotations

import importlib
import typing as typ

#: The complete supported surface of :mod:`cmd_mox.ipc`, in sorted order.
#: Every deliberate removal or addition must update this snapshot so an
#: accidental re-export cannot quietly rejoin the package namespace.
_EXPECTED_EXPORTS: typ.Final[tuple[str, ...]] = (
    "DEFAULT_CONNECT_BACKOFF",
    "DEFAULT_CONNECT_JITTER",
    "DEFAULT_CONNECT_RETRIES",
    "KIND_INVOCATION",
    "KIND_PASSTHROUGH_RESULT",
    "MESSAGE_KINDS",
    "MIN_RETRY_SLEEP",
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
    "RetryStrategy",
    "TimeoutConfig",
    "calculate_retry_delay",
    "invoke_server",
    "report_passthrough_result",
    "retry_with_backoff",
)


def test_ipc_public_api_exports_exactly_the_snapshot() -> None:
    """cmd_mox.ipc should export exactly the documented surface."""
    ipc = importlib.import_module("cmd_mox.ipc")

    assert tuple(ipc.__all__) == _EXPECTED_EXPORTS, (
        "cmd_mox.ipc.__all__ changed; update the snapshot deliberately"
    )


def test_ipc_package_does_not_re_export_the_random_module() -> None:
    """The stdlib random module must not leak through the package namespace."""
    ipc = importlib.import_module("cmd_mox.ipc")

    assert not hasattr(ipc, "random"), (
        "cmd_mox.ipc must not export the process-wide random module"
    )
