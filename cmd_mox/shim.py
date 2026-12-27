#!/usr/bin/env python3
"""Generic command shim entry point for CmdMox."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_ROOT) not in sys.path:
    # Symlinked launchers may run outside the installed environment.
    sys.path.insert(0, str(_PACKAGE_ROOT))
from cmd_mox import _stdin_capture  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap package path first
from cmd_mox._shim_config import ShimConfig, ShimConfigError  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap package path first
from cmd_mox._shim_failures import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap package path first
    ShimEventContext,
    emit_shim_failure,
    exit_ipc_error,
)
from cmd_mox._shim_output import _exit_without_joining_workers, _write_response  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap package path first
from cmd_mox._shim_runtime import _create_invocation, _execute_invocation  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap package path first


def main() -> None:
    """Connect to the IPC server and execute the command behaviour.

    One absolute deadline is anchored here, before stdin capture, and shared
    with the request and any passthrough report on both transports. On Windows
    a request that expires at the deadline may take up to a further second to
    cancel and drain its overlapped I/O before the timeout is reported.

    Notes
    -----
    In-process callers receive ``SystemExit`` and keep ownership of ``sys.stdin``;
    a stdin worker abandoned at the deadline only finishes once that stream
    closes or reaches EOF. :func:`_run_as_script` adds the process-exit
    boundary for the standalone shim.
    """
    config_started = time.perf_counter()
    try:
        config = ShimConfig.from_environ(os.environ, executable=sys.argv[0])
    except ShimConfigError as exc:
        emit_shim_failure(
            ShimEventContext("ipc.shim.config", "read_failed", config_started, None),
            exc,
        )
        exit_ipc_error(exc, operation="config")
    deadline = config.deadline_from(time.monotonic())
    invocation = _create_invocation(
        config.command_name, config.timeout, deadline=deadline
    )
    response = _execute_invocation(
        invocation, config.timeout, deadline=deadline, config=config
    )
    _write_response(response, correlation_id=invocation.invocation_id)


def _run_as_script() -> None:
    """Run :func:`main` as the standalone shim entry point.

    A reader worker that outlived its deadline cannot be joined: it is blocked
    in a read that only the stream's owner can end. Letting the interpreter
    shut down would wait for that daemon thread, so an unmanaged worker makes
    ``os._exit`` the only way out that still reports the intended status.

    Raises
    ------
    SystemExit
        Re-raised unchanged when no worker was abandoned, so normal shim exits
        keep their usual interpreter shutdown.
    """
    try:
        main()
    except SystemExit as exc:
        if not _stdin_capture.outstanding_workers():
            raise
        # Non-integer statuses (an exit carried a message string) signal an
        # abnormal termination, so they must never be reported as success.
        status = exc.code if isinstance(exc.code, int) else 1
        _exit_without_joining_workers(status)


if __name__ == "__main__":  # pragma: no cover - manual entry
    _run_as_script()
