"""Run real commands through Cuprum, imported only when a passthrough runs.

CmdMox's passthrough path launches a real child through Cuprum. Importing
Cuprum costs several hundred milliseconds in a fresh interpreter because it
pulls in its concurrent, stream-settlement and process-handle machinery, while
the shim that reaches this module is a short-lived, one-shot process. The
dependency is therefore imported inside :func:`run_command`, which only the
passthrough branch calls, so every interaction a double answers stays on the
standard library's fast path.

**System-Python fallback.** A POSIX shim is a ``#!/usr/bin/env python3`` script,
so a shim launched from a checkout can run under a system interpreter that
cannot import the virtual environment's Cuprum. The mocked-call path is
unaffected (it never imports Cuprum), but the passthrough path must still run
the real command: the shim's contract is that it starts under a system Python
outside the virtual environment. When Cuprum is not importable — or is only
partially installed, so some of the symbols a launch needs are missing —
:func:`run_command` therefore falls back to an equivalent
:func:`subprocess.run` launch rather than failing. The fallback reproduces the
same text capture, environment, deadline and newline contract, so callers
cannot tell which path ran.

This module returns a :class:`CommandOutcome` and deliberately lets launch
exceptions escape: builtin ``FileNotFoundError`` and ``PermissionError``, and a
``TimeoutError`` (Cuprum's ``TimeoutExpired``, or the standard library's
``subprocess.TimeoutExpired`` from the fallback).
:func:`cmd_mox.command_runner.execute_command` translates them by their builtin
types, so no Cuprum exception class is imported here.
"""

from __future__ import annotations

import dataclasses as dc
import locale
import os
import subprocess
import time
import typing as typ

if typ.TYPE_CHECKING:  # pragma: no cover - annotation-only imports
    import collections.abc as cabc
    import types
    from pathlib import Path

    from cuprum import ProcessGroupPolicy as CuprumGroupPolicy
    from cuprum import Program as CuprumProgram
    from cuprum import ProgramCatalogue as CuprumCatalogue
    from cuprum import StdinInput as CuprumStdin
    from cuprum.context import EnvMode as CuprumEnvMode
    from cuprum.sh import ExecutionContext as CuprumContext
    from cuprum.sh import SafeCmd


@dc.dataclass(frozen=True, slots=True)
class ImportOutcome:
    """The result of warming Cuprum before a passthrough launch.

    Attributes
    ----------
    available : bool
        Whether Cuprum imported and the launch will use it. ``False`` means the
        standard-library fallback will run.
    elapsed : float
        Seconds the import attempt consumed, whether it succeeded or failed. The
        shim extends its IPC deadline by this much so the cost is not charged to
        the caller's budget.
    """

    available: bool
    elapsed: float


@dc.dataclass(frozen=True, slots=True)
class LaunchRequest:
    """Everything one real-command launch needs.

    Attributes
    ----------
    executable : pathlib.Path
        Absolute executable path the shim resolved.
    arguments : collections.abc.Sequence[str]
        Argument vector for the child.
    stdin : str
        Text supplied to the child's standard input.
    env : dict[str, str]
        Fully merged child environment.
    timeout : float
        Execution deadline in seconds.
    cuprum_available : bool
        Whether to launch through Cuprum. The shim passes the flag it got from
        :func:`warm`; ``False`` runs the standard-library fallback. Carried here
        rather than as a separate ``run_command`` argument so the launch
        decision travels with the request and callers stay within a small
        argument list.
    """

    executable: Path
    arguments: cabc.Sequence[str]
    stdin: str
    env: dict[str, str]
    timeout: float
    cuprum_available: bool = True


@dc.dataclass(frozen=True, slots=True)
class CommandOutcome:
    """The captured result of a real command run through Cuprum.

    Attributes
    ----------
    stdout : str
        Decoded standard output.
    stderr : str
        Decoded standard error.
    exit_code : int
        The child's exit status.
    """

    stdout: str
    stderr: str
    exit_code: int


class _CuprumApi(typ.NamedTuple):
    """Every Cuprum symbol one launch needs, bound at a single import.

    Loading them together makes a partial installation (a package whose
    ``sh`` imports but whose top-level ``StdinInput`` does not, or the
    reverse) fail here rather than halfway through a launch. Selection and
    execution therefore cannot disagree about whether Cuprum is usable.
    """

    stdin_input: type[CuprumStdin]
    execution_context: type[CuprumContext]
    process_group_policy: type[CuprumGroupPolicy]
    env_mode: type[CuprumEnvMode]
    program: cabc.Callable[[str], CuprumProgram]
    catalogue: type[CuprumCatalogue]
    sh: types.ModuleType


def _load_cuprum() -> _CuprumApi | None:
    """Import every Cuprum symbol a launch needs, or return ``None``.

    This is the module's single import boundary for Cuprum. Any failure —
    including a partially installed package that provides some symbols but
    not others — reports Cuprum as unusable so the caller runs the
    standard-library fallback instead of raising mid-launch.

    Returns
    -------
    _CuprumApi or None
        The bound symbols, or ``None`` when Cuprum cannot serve a launch.
    """
    try:
        from cuprum import (
            ExecutionContext,
            ProcessGroupPolicy,
            Program,
            ProgramCatalogue,
            StdinInput,
            sh,
        )
        from cuprum.context import EnvMode
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - any import failure means the fallback runs; never traceback
        return None
    return _CuprumApi(
        stdin_input=StdinInput,
        execution_context=ExecutionContext,
        process_group_policy=ProcessGroupPolicy,
        env_mode=EnvMode,
        program=Program,
        catalogue=ProgramCatalogue,
        sh=sh,
    )


def _execution_context(api: _CuprumApi, env: dict[str, str]) -> CuprumContext:
    """Return a Cuprum context that reproduces the shim's child environment.

    ``EnvMode.REPLACE`` is required because the shim has already merged
    ``PATH``, the invocation environment and the expectation overrides: the
    child must see exactly that mapping, not the shim's own variables.
    ``OVERLAY`` would reintroduce them. The encoding and error handler match
    ``subprocess.run(text=True)`` so the text contract is unchanged.

    ``ProcessGroupPolicy.INHERIT`` is the default and is kept here. ``OWN_GROUP``
    would reap a timed-out command's descendants, but it raises on Windows
    (POSIX process groups do not exist there), and on POSIX it reaches only
    descendants that stay in the owned group. It also starts the child in a new
    session, which detaches it from the caller's controlling terminal: a
    passthrough command that opens ``/dev/tty`` or prompts would fail, and a
    terminal ``SIGINT`` or ``SIGHUP`` would no longer reach it. The launch this
    replaces (``subprocess.run``) inherited the session, so ``INHERIT`` preserves
    the observable behaviour. The trade-off is documented in
    ``docs/developers-guide.md``.

    ``cancel_grace`` is set to zero. Cuprum otherwise waits up to half a second
    after ``SIGTERM`` before sending ``SIGKILL``, so a child that ignores
    ``SIGTERM`` would outlive the deadline the previous ``subprocess.run`` path
    enforced. That extra time is charged to the shim's shared IPC budget and can
    starve the result report, so the timeout terminates the child at the
    deadline, as before.

    Returns
    -------
    cuprum.sh.ExecutionContext
        Context carrying the supplied environment and text policy.
    """
    return api.execution_context(
        env=dict(env),
        env_mode=api.env_mode.REPLACE,
        encoding=locale.getpreferredencoding(do_setlocale=False),
        errors="strict",
        process_group=api.process_group_policy.INHERIT,
        cancel_grace=0.0,
    )


def _build_command(api: _CuprumApi, request: LaunchRequest) -> SafeCmd:
    """Return a runnable Cuprum command for the request.

    Returns
    -------
    cuprum.sh.SafeCmd
        Command that can be run synchronously.
    """
    program = api.program(str(request.executable))
    catalogue = api.catalogue.from_programs(program, name="cmd-mox-passthrough")
    return api.sh.make(program, catalogue=catalogue)(*request.arguments)


def _translate_newlines(text: str) -> str:
    r"""Translate universal newlines the way ``subprocess.run(text=True)`` did.

    ``text=True`` wrapped the decoded stream in a universal-newline reader, so
    a child that wrote ``\\r\\n`` or a bare ``\\r`` reached the caller as ``\\n``.
    Cuprum decodes the retained bytes without that pass, so the adapter restores
    it to keep the passthrough text contract identical.

    Returns
    -------
    str
        The text with ``\\r\\n`` and ``\\r`` collapsed to ``\\n``.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _encode_stdin(text: str) -> str:
    r"""Apply the platform line translation ``subprocess`` uses for text stdin.

    ``subprocess.run(text=True)`` wrapped stdin in a text writer, which on
    Windows translates ``\\n`` to ``os.linesep`` (``\\r\n``) before the bytes
    reach the child. Cuprum's ``StdinInput(text=...)`` encodes the string
    directly, so a child reading stdin as bytes would see LF where the old path
    gave CRLF. Translate here, only on Windows, so both platforms match the
    prior behaviour. POSIX ``os.linesep`` is ``\\n``, so the translation is a
    no-op there and is skipped.

    Returns
    -------
    str
        The stdin text with platform newline translation applied.
    """
    if os.linesep == "\n":
        return text
    return text.replace("\n", os.linesep)


def _run_without_cuprum(request: LaunchRequest) -> CommandOutcome:
    """Run the command with the standard library when Cuprum is unavailable.

    This is the system-Python fallback. It reproduces the previous
    ``subprocess.run`` launch exactly: a text-mode capture with the merged
    environment, the invocation's stdin as input, and universal-newline
    translation. The newline pass is redundant for ``text=True`` but harmless,
    and keeping it makes both paths produce byte-identical text.

    Returns
    -------
    CommandOutcome
        Decoded output and the child's exit status.
    """
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - sanitized absolute path, no shell
        [str(request.executable), *request.arguments],
        input=request.stdin,
        capture_output=True,
        text=True,
        env=dict(request.env),
        shell=False,
        timeout=request.timeout,
        check=False,
    )
    return CommandOutcome(
        stdout=_translate_newlines(result.stdout),
        stderr=_translate_newlines(result.stderr),
        exit_code=result.returncode,
    )


def _import_error_category(exc: BaseException) -> str:
    """Map an import failure to a closed-set category for counters.

    A bounded category keeps counter cardinality fixed. The class name is the
    only thing inspected; the exception message is never recorded, so a broken
    install cannot leak a path or credential through this channel.

    Returns
    -------
    str
        One of ``"module_not_found"``, ``"import_error"``, ``"os_error"`` or
        ``"other"``.
    """
    match exc:
        case ModuleNotFoundError():
            return "module_not_found"
        case ImportError():
            return "import_error"
        case OSError():
            return "os_error"
        case _:
            return "other"


def warm() -> ImportOutcome:
    """Import Cuprum now, reporting whether it is available and the cost.

    Importing Cuprum costs hundreds of milliseconds. On the passthrough path
    that cost is otherwise charged inside the shim's anchored IPC deadline, so a
    tight ``CMOX_IPC_TIMEOUT`` can leave too little budget to report a
    successful child result. The shim calls this on the passthrough branch and
    extends its deadline by ``elapsed``, so the import is not counted against
    the caller's budget. The returned ``available`` flag tells the shim which
    launch path ``run_command`` will take, so this function owns the import
    decision in one place rather than caching it in module state.

    Returns
    -------
    ImportOutcome
        Whether Cuprum is available, and the seconds the attempt consumed.

    Notes
    -----
    The shim calls this outside ``execute_command``'s exception handler, so it
    must never raise. Any import failure — a missing module, a broken native
    extension raising ``ImportError``, or an ``OSError`` during a partial
    install — is reported as ``available=False``; the passthrough then uses the
    standard-library fallback rather than surfacing a traceback. The outcome is
    recorded as a bounded event: the sanitized exception class name as a
    closed-set ``error_category`` on failure, and the import duration in
    milliseconds. The exception message is never recorded.
    """
    # Deferred: a mocked interaction must never pay this cost.
    start = time.perf_counter()
    try:
        import cuprum
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a passthrough must not traceback on any import failure
        elapsed = time.perf_counter() - start
        _record_passthrough_event(
            "ipc.passthrough.import",
            "unavailable",
            duration_ms=elapsed * 1000.0,
            error_category=_import_error_category(exc),
        )
        return ImportOutcome(available=False, elapsed=elapsed)
    # Reference the module so the import is not reported as dead; the point is
    # the side effect of loading it, not any attribute.
    _ = cuprum.__name__
    elapsed = time.perf_counter() - start
    _record_passthrough_event(
        "ipc.passthrough.import", "available", duration_ms=elapsed * 1000.0
    )
    return ImportOutcome(available=True, elapsed=elapsed)


def _record_passthrough_event(
    operation: str,
    outcome: str,
    *,
    duration_ms: float | None = None,
    error_category: str | None = None,
) -> None:
    """Record one bounded passthrough event without logging it.

    ``_observability.record`` touches only the in-process counter and any
    active capture buffer. It deliberately does not log: a shim runs inside the
    launched command's process, and a logging handler the interpreter
    configured (for example through ``sitecustomize``) could route a record to
    stderr and corrupt the command's captured output. No field names the
    command, its arguments, its environment, or an exception message, so none
    of them can leak.
    """
    from cmd_mox.ipc import _observability

    _observability.record(
        _observability.IPCEvent(
            operation=operation,
            outcome=outcome,
            duration_ms=duration_ms,
            error_category=error_category,
        )
    )


def _run_through_cuprum(api: _CuprumApi, request: LaunchRequest) -> CommandOutcome:
    """Launch the command through Cuprum.

    Returns
    -------
    CommandOutcome
        Decoded output and the child's exit status.
    """
    result = _build_command(api, request).run_sync(
        stdin=api.stdin_input(text=_encode_stdin(request.stdin)),
        context=_execution_context(api, request.env),
        timeout=request.timeout,
    )
    return CommandOutcome(
        stdout=_translate_newlines(result.stdout),
        stderr=_translate_newlines(result.stderr),
        exit_code=result.exit_code,
    )


def _select_launch(request: LaunchRequest) -> tuple[str, _CuprumApi | None]:
    """Return the launch-path label and the Cuprum API to use.

    The API is loaded once here, so the label and the code that actually runs
    cannot disagree: a partial Cuprum installation reports ``"fallback"`` and
    returns no API, and the launch never re-imports Cuprum behind the label's
    back. Deciding before the timed launch also keeps the observability label
    correct when the launch itself raises.

    Returns
    -------
    tuple[str, _CuprumApi or None]
        ``"cuprum"`` with its API, or ``"fallback"`` with ``None``.
    """
    if not request.cuprum_available:
        return "fallback", None
    api = _load_cuprum()
    if api is None:
        return "fallback", None
    return "cuprum", api


def run_command(request: LaunchRequest) -> CommandOutcome:
    """Run one real command and return its captured outcome.

    The launch runs through Cuprum when ``request.cuprum_available`` is set
    and Cuprum's symbols all import, and through the standard library
    otherwise, so a shim started under a system Python outside the virtual
    environment still runs the real command (see the module docstring). The
    path taken is recorded as a bounded event, in a ``finally`` so a launch
    that raises is still reported.

    Parameters
    ----------
    request : LaunchRequest
        The executable, arguments, stdin, environment, deadline and the Cuprum
        availability flag the shim passed from :func:`warm`.

    Returns
    -------
    CommandOutcome
        Decoded output and the child's exit status.
    """
    outcome, api = _select_launch(request)
    started = time.perf_counter()
    try:
        if api is None:
            return _run_without_cuprum(request)
        return _run_through_cuprum(api, request)
    finally:
        _record_passthrough_event(
            "ipc.passthrough.launch",
            outcome,
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )
