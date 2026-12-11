"""Deprecated compatibility re-exports for the former IPC model module.

Import the four domain values from :mod:`cmd_mox.ipc` instead. This module is
retained only for existing callers and will be removed in 0.4.0.
"""

import warnings

from cmd_mox.domain import Invocation, PassthroughRequest, PassthroughResult, Response

warnings.warn(
    "cmd_mox.ipc.models is deprecated; import Invocation, PassthroughRequest, "
    "PassthroughResult, and Response from cmd_mox.ipc instead. The module will "
    "be removed in 0.4.0.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = ["Invocation", "PassthroughRequest", "PassthroughResult", "Response"]
