"""Capture shim invocations and dispatch IPC and passthrough requests."""

from __future__ import annotations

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

    from cmd_mox._shim_config import ShimConfig
    from cmd_mox._shim_failures import ShimEventOutcome as _StdinOutcome
    from cmd_mox._stdin_capture import _Strategy as _StdinStrategy
from cmd_mox import _path_utils as path_utils
from cmd_mox import _stdin_capture
from cmd_mox._shim_failures import (
    ShimEventContext,
    emit_shim_event,
    emit_shim_failure,
    exit_ipc_error,
)
from cmd_mox._shim_output import _write_response_stream
from cmd_mox._stdin_system import SYSTEM_STDIN, StdinSystem, system_stdin
from cmd_mox.command_runner import PassthroughOptions, run_passthrough
from cmd_mox.environment import CMOX_IPC_SOCKET_ENV, CMOX_REAL_COMMAND_ENV_PREFIX
from cmd_mox.errors import StdinTimeoutError
from cmd_mox.ipc import (
    Invocation,
    PassthroughRequest,
    PassthroughResult,
    Response,
    invoke_server,
    report_passthrough_result,
)
from cmd_mox.ipc.deadline import remaining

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
    ) -> ShimEventContext:
        """Build the bounded event describing one capture boundary."""
        return ShimEventContext(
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
        emit_shim_failure(
            stdin_event(outcome, worker_alive=worker_alive),
            exc,
        )
        exit_ipc_error(exc, operation="stdin_read")

    try:
        # The probe belongs inside the handler: a closed text stream raises
        # ValueError from ``isatty()`` itself, before any read is attempted.
        if stream.isatty():
            emit_shim_event(stdin_event("success"))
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
    emit_shim_event(stdin_event("success"))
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

    """
    if deadline is None:
        return timeout
    return remaining(deadline)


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
    request_started = time.perf_counter()
    try:
        request_timeout = _dispatch_timeout(
            timeout,
            deadline,
            operation=_SHIM_IPC_REQUEST_OPERATION,
            started=request_started,
            correlation_id=invocation.invocation_id,
        )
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
        exit_ipc_error(exc)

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


def _dispatch_timeout(  # ruff: ignore[too-many-parameters] - duration and correlation metadata stay bound to deadline expiry
    timeout: float,
    deadline: float | None,
    *,
    operation: typ.Literal["ipc.shim.ipc_request", "ipc.shim.passthrough_report"],
    started: float,
    correlation_id: str | None,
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
        emit_shim_failure(
            ShimEventContext(operation, "deadline_expired", started, correlation_id),
            exc,
        )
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
    directive = typ.cast("PassthroughRequest", response.passthrough)

    # Cuprum's import is charged inside the shim's anchored IPC budget unless it
    # is excluded. Warm it here, extend the deadline by exactly the time it
    # took, and pass its availability through so the launch decision is made
    # once. This lets a harness with a tight CMOX_IPC_TIMEOUT still report the
    # child's result, and keeps the fallback choice out of module state.
    from cmd_mox import _cuprum_execution
    from cmd_mox._passthrough_span import _passthrough_span

    import_outcome = _cuprum_execution.warm()
    if deadline is not None:
        deadline += import_outcome.elapsed

    report_started = time.perf_counter()
    with _passthrough_span("execute", lambda: directive.invocation_id):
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
        report_timeout = _dispatch_timeout(
            timeout,
            deadline,
            operation=_SHIM_PASSTHROUGH_REPORT_OPERATION,
            started=report_started,
            correlation_id=invocation.invocation_id,
        )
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
        exit_ipc_error(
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
