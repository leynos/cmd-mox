"""Bounded diagnostics and stream failures for the command shim."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import sys
import typing as typ

from cmd_mox import _path_utils
from cmd_mox._correlation import bounded_correlation_id
from cmd_mox._shim_config import ShimConfigError
from cmd_mox.errors import StdinTimeoutError
from cmd_mox.ipc import _observability

_STDIN_READ_OPERATION: typ.Final[str] = "ipc.shim.stdin_read"

type _FailureOperation = typ.Literal[
    "ipc_request",
    "config",
    "stdin_read",
    "passthrough_report",
    "response_write",
    "response_flush",
]
type _ShimEventOperation = typ.Literal[
    "ipc.shim.stdin_read",
    "ipc.shim.response_stream",
    "ipc.shim.passthrough_report",
    "ipc.shim.ipc_request",
    "ipc.shim.config",
]
type ShimEventOutcome = typ.Literal[
    "success", "read_failed", "write_failed", "flush_failed", "deadline_expired"
]
type ResponseFailure = tuple[typ.Literal["response_write", "response_flush"], Exception]


@dataclasses.dataclass(frozen=True, slots=True)
class ShimEventContext:
    """Capture bounded metadata shared by one shim observability event.

    ``strategy``, ``worker_alive`` and ``outstanding_workers`` describe the
    stdin capture boundary. Every value is from a closed set or a small
    integer, and no field carries stream content or exception text.
    """

    operation: _ShimEventOperation
    outcome: ShimEventOutcome
    started: float
    correlation_id: str | None
    strategy: _observability.StdinStrategy | None = None
    worker_alive: bool | None = None
    outstanding_workers: int | None = None


_ERROR_DETAILS: dict[tuple[bool, _FailureOperation], str] = {
    (False, "ipc_request"): "IPC operation failed",
    (True, "ipc_request"): "IPC operation timed out",
    (False, "stdin_read"): "stdin read failed",
    # ``StdinTimeoutError`` is printed verbatim; this entry covers only a bare
    # ``TimeoutError`` raised by a stream's own text read.
    (True, "stdin_read"): "timed out reading stdin",
    (False, "passthrough_report"): "passthrough reporting failed",
    (True, "passthrough_report"): "timed out reporting passthrough",
    (False, "response_write"): "response stream write failed",
    (True, "response_write"): "timed out writing response stream",
    (False, "response_flush"): "response stream flush failed",
    (True, "response_flush"): "timed out flushing response stream",
}
_ERROR_CATEGORIES: tuple[tuple[type[Exception], str], ...] = (
    (BrokenPipeError, "BrokenPipeError"),
    (TimeoutError, "TimeoutError"),
    (ConnectionError, "ConnectionError"),
    (UnicodeError, "UnicodeError"),
    (OSError, "OSError"),
    (json.JSONDecodeError, "JSONDecodeError"),
    (ValueError, "ValueError"),
    (RuntimeError, "RuntimeError"),
)


def exit_ipc_error(
    exc: Exception,
    exit_code: int = 1,
    *,
    operation: _FailureOperation = "ipc_request",
) -> typ.NoReturn:
    """Print a bounded IPC diagnostic and terminate with a controlled status."""
    # A closed stderr cannot prevent the shim from returning a known status.
    with contextlib.suppress(OSError, ValueError):
        detail = _safe_error_detail(exc, operation)
        print(f"IPC error: {detail}", file=sys.stderr)
    sys.exit(exit_code)


def _safe_error_detail(exc: Exception, operation: _FailureOperation) -> str:
    """Return a fixed diagnostic that does not expose exception text.

    Returns
    -------
    str
        Safe message selected from the operation and timeout state.
    """
    match exc:
        case ShimConfigError():
            return exc.safe_detail
        case StdinTimeoutError():
            # The timeout carries only the configured deadline. Other
            # exception text could expose command or environment values.
            return str(exc)
        case _:
            return _ERROR_DETAILS[isinstance(exc, TimeoutError), operation]


def _bounded_error_category(exc: Exception) -> str:
    """Map caught failures to a closed set of log-safe categories.

    Returns
    -------
    str
        A known exception class name, or ``Exception`` for other failures.
    """
    return next(
        (
            category
            for exception_type, category in _ERROR_CATEGORIES
            if isinstance(exc, exception_type)
        ),
        "Exception",
    )


def emit_shim_event(
    context: ShimEventContext, *, error_category: str | None = None
) -> None:
    """Emit bounded shim metadata without exception or stream content.

    A stdin capture reports a strategy and reader-worker state, so it is the
    dedicated :class:`~cmd_mox.ipc._observability.StdinCaptureEvent`. The
    remaining shim operations describe an IPC exchange and stay
    :class:`~cmd_mox.ipc._observability.IPCEvent`, where the error category is
    meaningful and countable.
    """
    duration_ms = _observability.elapsed_ms(context.started)
    correlation_id = bounded_correlation_id(context.correlation_id)
    logger = logging.getLogger("cmd_mox.shim")
    if context.operation == _STDIN_READ_OPERATION:
        _observability.emit(
            _observability.StdinCaptureEvent(
                operation=context.operation,
                outcome=context.outcome,
                error_category=error_category,
                duration_ms=duration_ms,
                correlation_id=correlation_id,
                strategy=context.strategy,
                worker_alive=context.worker_alive,
                outstanding_workers=context.outstanding_workers,
            ),
            logger=logger,
        )
        return
    transport: _observability.Transport = (
        "named_pipe" if _path_utils.IS_WINDOWS else "unix"
    )
    _observability.emit(
        _observability.IPCEvent(
            operation=context.operation,
            transport=transport,
            outcome=context.outcome,
            error_category=error_category,
            duration_ms=duration_ms,
            correlation_id=correlation_id,
        ),
        logger=logger,
    )


def emit_shim_failure(context: ShimEventContext, exc: Exception) -> None:
    """Emit bounded shim failure metadata without exception details."""
    emit_shim_event(context, error_category=_bounded_error_category(exc))
