#!/usr/bin/env python3
"""Generic command shim for CmdMox."""

from __future__ import annotations

import contextlib
import dataclasses as dc
import json
import os
import sys
import time
import typing as typ
import uuid
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox._shim_failures import _ShimEventOutcome as _StdinOutcome
    from cmd_mox._stdin_capture import _Strategy as _StdinStrategy

_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_ROOT) not in sys.path:
    # Ensure the package is importable when executed via symlinks from a
    # temporary shim directory or when the invoking interpreter lacks the
    # project on sys.path (e.g., system python outside the venv).
    sys.path.insert(0, str(_PACKAGE_ROOT))


from cmd_mox import _path_utils as path_utils, _stdin_capture  # ruff: ignore[module-import-not-at-top-of-file, unsorted-imports] - shim adds the package root before package imports
from cmd_mox._stdin_system import SYSTEM_STDIN, StdinSystem, system_stdin  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
from cmd_mox._shim_config import ShimConfig, ShimConfigError  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
from cmd_mox._shim_failures import (  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
    _ShimEventContext,
    _emit_shim_event,
    _emit_shim_failure,
    _exit_ipc_error,
    _write_response_stream,
)
from cmd_mox.command_runner import PassthroughOptions, run_passthrough  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
from cmd_mox.environment import (  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
    CMOX_IPC_SOCKET_ENV,
    CMOX_REAL_COMMAND_ENV_PREFIX,
)
from cmd_mox.errors import StdinTimeoutError  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
from cmd_mox.ipc import (  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports
    Invocation,
    PassthroughRequest,
    PassthroughResult,
    Response,
    invoke_server,
    report_passthrough_result,
)
from cmd_mox.ipc.deadline import remaining  # ruff: ignore[module-import-not-at-top-of-file] - shim adds the package root before package imports

_SHIM_STDIN_READ_OPERATION = "ipc.shim.stdin_read"
_SHIM_PASSTHROUGH_REPORT_OPERATION = "ipc.shim.passthrough_report"
_SHIM_IPC_REQUEST_OPERATION = "ipc.shim.ipc_request"


@dc.dataclass(frozen=True, slots=True)
class _InvocationDependencies:
    """Bind stdin operations and clocks for one invocation."""

    stdin_stream: _StdinTextStream
    monotonic_clock: cabc.Callable[[], float]
    duration_clock: cabc.Callable[[], float]
    stdin_system: StdinSystem = SYSTEM_STDIN


class _StdinTextStream(typ.Protocol):
    """Text stream the shim captures before contacting the IPC server."""

    def isatty(self) -> bool:
        """Return whether the stream is attached to a terminal."""

    def read(self) -> str:
        """Read text directly when the stream cannot be bounded."""


def _system_invocation_dependencies() -> _InvocationDependencies:
    """Bind process stdin operations and clocks at the system boundary.

    Returns
    -------
    _InvocationDependencies
        Dependencies backed by process stdin and the system clocks.
    """
    return _InvocationDependencies(
        stdin_stream=sys.stdin,
        monotonic_clock=time.monotonic,
        duration_clock=time.perf_counter,
        stdin_system=system_stdin(),
    )


def _normalize_windows_arg(arg: str) -> str:
    """Collapse doubled Windows batch carets in a command argument.

    Parameters
    ----------
    arg : str
        Argument as received after batch-file processing.

    Returns
    -------
    str
        Argument with redundant caret escaping removed on Windows.
    """
    if not path_utils.IS_WINDOWS or "^^" not in arg:
        return arg

    # Batch processing may introduce multiple layers of caret doubling. Reduce
    # until no escape pairs remain so downstream code sees the intended text.
    while "^^" in arg:
        arg = arg.replace("^^", "^")
    return arg


def _capture_budget(timeout: float, deadline: float | None) -> float:
    """Return the share of the shim's anchored budget left for stdin capture.

    The shim anchors one absolute deadline at start-up, so capture spends what
    start-up left rather than starting a fresh budget.

    Returns
    -------
    float
        Seconds left before *deadline*, or *timeout* when none was anchored.

    Raises
    ------
    StdinTimeoutError
        The anchored deadline expired before the capture could begin.
    """
    try:
        return _timeout_remaining(timeout, deadline)
    except TimeoutError:
        # The shared budget reports the transport's timeout error, but the
        # capture boundary owns a stdin-specific diagnostic.
        raise StdinTimeoutError(timeout, worker_alive=False) from None


def _capture_stdin(
    timeout: float,
    invocation_id: str,
    dependencies: _InvocationDependencies,
    *,
    deadline: float | None = None,
) -> str:
    """Capture non-terminal stdin, reporting failures through the shim.

    *timeout* is the configured ``CMOX_IPC_TIMEOUT`` and names the value in
    diagnostics; *deadline* is the absolute start-up budget the capture may
    spend, or ``None`` when the caller anchored none.

    Returns
    -------
    str
        The captured text, or ``""`` for terminal input.
    """
    stream = dependencies.stdin_stream
    stdin_started = dependencies.duration_clock()
    selected: list[_StdinStrategy] = []

    def stdin_event(
        outcome: _StdinOutcome, *, worker_alive: bool | None = None
    ) -> _ShimEventContext:
        """Build the bounded event describing one capture boundary."""
        return _ShimEventContext(
            _SHIM_STDIN_READ_OPERATION,
            outcome,
            stdin_started,
            invocation_id,
            strategy=selected[0] if selected else None,
            worker_alive=worker_alive,
            outstanding_workers=len(_stdin_capture.outstanding_workers()),
        )

    def report_stdin_failure(
        exc: Exception,
        outcome: _StdinOutcome,
        *,
        worker_alive: bool | None = None,
    ) -> typ.NoReturn:
        """Record a bounded stdin failure and terminate the shim."""
        _emit_shim_failure(
            stdin_event(outcome, worker_alive=worker_alive),
            exc,
        )
        _exit_ipc_error(exc, operation="stdin_read")

    try:
        # The probe belongs inside the handler: a closed text stream raises
        # ValueError from ``isatty()`` itself, before any read is attempted.
        if stream.isatty():
            _emit_shim_event(stdin_event("success"))
            return ""
        text = _stdin_capture.read_stdin(
            typ.cast("_stdin_capture._StdinStream", stream),
            _capture_budget(timeout, deadline),
            options=_stdin_capture._CaptureOptions(
                clock=dependencies.monotonic_clock,
                on_selected=selected.append,
            ),
            system=dependencies.stdin_system,
        )
    except StdinTimeoutError as exc:
        # A timed-out capture never contacts IPC: the command would otherwise
        # run with a truncated body the caller never finished sending. The
        # capture spends what start-up left of the anchored budget, but the
        # diagnostic names the configured timeout, so callers see the value
        # they set however much of it start-up consumed.
        report_stdin_failure(
            StdinTimeoutError(timeout, worker_alive=exc.worker_alive),
            "deadline_expired",
            worker_alive=exc.worker_alive,
        )
    except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
        report_stdin_failure(exc, "read_failed")
    _emit_shim_event(stdin_event("success"))
    return text


def _create_invocation(
    cmd_name: str,
    timeout: float,
    *,
    deadline: float | None = None,
    dependencies: _InvocationDependencies | None = None,
) -> Invocation:
    """Create an invocation from command-line arguments and stdin.

    Parameters
    ----------
    cmd_name : str
        Command name associated with the shim process.
    timeout : float
        Deadline in seconds for capturing non-interactive standard input.
    deadline : float or None, optional
        Absolute start-up deadline the capture must spend, or ``None`` to give
        capture the full *timeout*.
    dependencies : _InvocationDependencies or None, optional
        Stdin operations and clocks, or process-backed dependencies when omitted.

    Returns
    -------
    Invocation
        Invocation containing arguments, stdin, and a copied environment.
    """
    invocation_id = uuid.uuid4().hex
    if dependencies is None:
        dependencies = _system_invocation_dependencies()
    stdin_data = _capture_stdin(timeout, invocation_id, dependencies, deadline=deadline)
    env: dict[str, str] = dict(os.environ)  # shallow copy is sufficient (str -> str)
    argv = sys.argv[1:]
    if path_utils.IS_WINDOWS:
        argv = [_normalize_windows_arg(arg) for arg in argv]
    return Invocation(
        command=cmd_name,
        args=argv,
        stdin=stdin_data,
        env=env,
        invocation_id=invocation_id,
    )


def _timeout_remaining(timeout: float, deadline: float | None) -> float:
    """Return the remaining shared budget, or the original timeout.

    Returns
    -------
    float
        Remaining time before *deadline*, or *timeout* when no deadline exists.

    Raises
    ------
    TimeoutError
        If the shared deadline has expired.
    """
    if deadline is None:
        return timeout
    try:
        return remaining(deadline)
    except TimeoutError:
        msg = "IPC operation timed out"
        raise TimeoutError(msg) from None


def _execute_invocation(
    invocation: Invocation,
    timeout: float,
    *,
    deadline: float | None = None,
    config: ShimConfig | None = None,
) -> Response:
    """Execute an invocation via IPC, handling passthrough if needed.

    Parameters
    ----------
    invocation : Invocation
        Invocation to send to the IPC server.
    timeout : float
        IPC timeout in seconds.
    deadline : float or None, optional
        Shared monotonic deadline for the request and any passthrough report.
    config : ShimConfig or None, optional
        Parsed endpoint and override for a standalone shim.

    Returns
    -------
    Response
        Response returned by the server or passthrough command.
    """
    failure = _ShimEventContext(
        _SHIM_IPC_REQUEST_OPERATION,
        "deadline_expired",
        time.perf_counter(),
        invocation.invocation_id,
    )
    try:
        request_timeout = _dispatch_timeout(timeout, deadline, failure)
        if config is None:
            response = invoke_server(
                invocation, timeout=request_timeout, deadline=deadline
            )
        else:
            response = invoke_server(
                invocation,
                timeout=request_timeout,
                deadline=deadline,
                socket_path=config.socket_path,
            )
    except (
        OSError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:  # pragma: no cover - network issues
        _exit_ipc_error(exc)

    if response.passthrough is not None:
        if config is None:
            response = _handle_passthrough(
                invocation, response, timeout, deadline=deadline
            )
        else:
            response = _handle_passthrough(
                invocation, response, timeout, deadline=deadline, config=config
            )
    return response


def _write_response(response: Response, *, correlation_id: str | None = None) -> None:
    """Write response to stdout/stderr and update environment if needed."""
    if response.env:
        os.environ |= response.env

    write_failures = [
        failure
        for stream_name, text in (
            ("stdout", response.stdout),
            ("stderr", response.stderr),
        )
        if (
            failure := _write_response_stream(
                stream_name, text, correlation_id=correlation_id
            )
        )
        is not None
    ]
    if write_failures:
        operation, exc = write_failures[0]
        _exit_ipc_error(
            exc,
            exit_code=response.exit_code or 1,
            operation=operation,
        )
    sys.exit(response.exit_code)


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
        _emit_shim_failure(
            _ShimEventContext("ipc.shim.config", "read_failed", config_started, None),
            exc,
        )
        _exit_ipc_error(exc, operation="config")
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


def _exit_without_joining_workers(status: int) -> typ.NoReturn:
    """Flush the response streams, then leave without waiting for workers."""
    for stream in (sys.stdout, sys.stderr):
        # A closed or broken stream must not change the status being reported.
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    os._exit(status)


def _dispatch_timeout(
    timeout: float,
    deadline: float | None,
    failure: _ShimEventContext,
) -> float:
    """Check the shared budget and record expiry before client dispatch.

    Returns
    -------
    float
        The remaining budget under the original shared deadline.

    Raises
    ------
    TimeoutError
        When the shared deadline expires before a client request can start.
    """
    try:
        return _timeout_remaining(timeout, deadline)
    except TimeoutError as exc:
        # The client cannot record failures that occur before dispatch.
        _emit_shim_failure(failure, exc)
        raise


def _handle_passthrough(  # ruff: ignore[too-many-parameters] - direct test callers retain the timeout and deadline alongside parsed configuration
    invocation: Invocation,
    response: Response,
    timeout: float,
    *,
    deadline: float | None = None,
    config: ShimConfig | None = None,
) -> Response:
    """Execute the real command and report its outcome to the server.

    Parameters
    ----------
    invocation : Invocation
        Original invocation to execute.
    response : Response
        Server response containing the passthrough directive.
    timeout : float
        IPC timeout in seconds.
    deadline : float or None, optional
        Shared monotonic deadline for the passthrough report.
    config : ShimConfig or None, optional
        Parsed endpoint and override for a standalone shim.

    Returns
    -------
    Response
        Response returned after the real command's result is reported.
    """
    directive = response.passthrough
    if directive is None:  # pragma: no cover - defensive guard
        return response

    # Cuprum's import is charged inside the shim's anchored IPC budget unless it
    # is excluded. Warm it here, extend the deadline by exactly the time it
    # took, and pass its availability through so the launch decision is made
    # once. This lets a harness with a tight CMOX_IPC_TIMEOUT still report the
    # child's result, and keeps the fallback choice out of module state.
    from cmd_mox import _cuprum_execution

    import_outcome = _cuprum_execution.warm()
    if deadline is not None:
        deadline += import_outcome.elapsed

    failure = _ShimEventContext(
        _SHIM_PASSTHROUGH_REPORT_OPERATION,
        "deadline_expired",
        time.perf_counter(),
        invocation.invocation_id,
    )
    if config is None:
        result_response = _run_real_command(
            invocation, directive, cuprum_available=import_outcome.available
        )
    else:
        result_response = _run_real_command(
            invocation,
            directive,
            cuprum_available=import_outcome.available,
            config=config,
        )
    passthrough_result = PassthroughResult(
        invocation_id=directive.invocation_id,
        stdout=result_response.stdout,
        stderr=result_response.stderr,
        exit_code=result_response.exit_code,
    )
    try:
        report_timeout = _dispatch_timeout(timeout, deadline, failure)
        if config is None:
            return report_passthrough_result(
                passthrough_result, timeout=report_timeout, deadline=deadline
            )
        return report_passthrough_result(
            passthrough_result,
            timeout=report_timeout,
            deadline=deadline,
            socket_path=config.socket_path,
        )
    except (OSError, RuntimeError, json.JSONDecodeError) as exc:
        for stream_name, text in (
            ("stdout", result_response.stdout),
            ("stderr", result_response.stderr),
        ):
            _write_response_stream(
                stream_name, text, correlation_id=invocation.invocation_id
            )
        _exit_ipc_error(
            exc,
            exit_code=result_response.exit_code or 1,
            operation="passthrough_report",
        )


def _run_real_command(
    invocation: Invocation,
    directive: PassthroughRequest,
    *,
    cuprum_available: bool = True,
    config: ShimConfig | None = None,
) -> Response:
    """Pass the shim's bound endpoint and override to the runner."""
    socket_path = config.socket_path if config else os.environ.get(CMOX_IPC_SOCKET_ENV)
    shim_dir = Path(socket_path).parent if socket_path else None
    override = (
        config.real_command_override
        if config
        else os.environ.get(f"{CMOX_REAL_COMMAND_ENV_PREFIX}{invocation.command}")
    )
    return run_passthrough(
        invocation,
        directive,
        options=PassthroughOptions(
            shim_dir=shim_dir,
            override=override,
            cuprum_available=cuprum_available,
        ),
    )


if __name__ == "__main__":  # pragma: no cover - manual entry
    _run_as_script()
