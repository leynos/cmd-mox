"""Run real commands through Cuprum, imported only when a passthrough runs.

CmdMox's passthrough path launches a real child through Cuprum. Importing
Cuprum costs several hundred milliseconds in a fresh interpreter because it
pulls in its concurrent, stream-settlement and process-handle machinery, while
the shim that reaches this module is a short-lived, one-shot process. The
dependency is therefore imported inside :func:`run_command`, which only the
passthrough branch calls, so every interaction a double answers stays on the
standard library's fast path.

This module returns a :class:`CommandOutcome` and deliberately lets Cuprum's
exceptions escape: builtin ``FileNotFoundError`` and ``PermissionError``, and
``TimeoutExpired`` (a ``TimeoutError``). :func:`cmd_mox.command_runner.execute_command`
translates them by their builtin types, so no Cuprum exception class is imported
here.
"""

from __future__ import annotations

import dataclasses as dc
import locale
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum.sh import ExecutionContext, SafeCmd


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
    """

    executable: Path
    arguments: cabc.Sequence[str]
    stdin: str
    env: dict[str, str]
    timeout: float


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


def _execution_context(env: dict[str, str]) -> ExecutionContext:
    """Return a Cuprum context that reproduces the shim's child environment.

    ``EnvMode.REPLACE`` is required because the shim has already merged
    ``PATH``, the invocation environment and the expectation overrides: the
    child must see exactly that mapping, not the shim's own variables.
    ``OVERLAY`` would reintroduce them. The encoding and error handler match
    ``subprocess.run(text=True)`` so the text contract is unchanged.

    ``ProcessGroupPolicy.INHERIT`` is the default and is kept here. ``OWN_GROUP``
    would reap a timed-out command's descendants, but it also starts the child
    in a new session, which detaches it from the caller's controlling terminal:
    a passthrough command that opens ``/dev/tty`` or prompts would fail, and a
    terminal ``SIGINT`` or ``SIGHUP`` would no longer reach it. The launch this
    replaces (``subprocess.run``) inherited the session, so ``INHERIT`` preserves
    the observable behaviour. The trade-off is documented in
    ``docs/developers-guide.md``.

    Returns
    -------
    cuprum.sh.ExecutionContext
        Context carrying the supplied environment and text policy.
    """
    from cuprum import ExecutionContext as _ExecutionContext
    from cuprum import ProcessGroupPolicy
    from cuprum.context import EnvMode

    return _ExecutionContext(
        env=dict(env),
        env_mode=EnvMode.REPLACE,
        encoding=locale.getpreferredencoding(do_setlocale=False),
        errors="strict",
        process_group=ProcessGroupPolicy.INHERIT,
    )


def _build_command(request: LaunchRequest) -> SafeCmd:
    """Return a runnable Cuprum command for the request.

    Returns
    -------
    cuprum.sh.SafeCmd
        Command that can be run synchronously.
    """
    from cuprum import (
        Program,
        ProgramCatalogue,
        sh,
    )

    program = Program(str(request.executable))
    catalogue = ProgramCatalogue.from_programs(program, name="cmd-mox-passthrough")
    return sh.make(program, catalogue=catalogue)(*request.arguments)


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


def run_command(request: LaunchRequest) -> CommandOutcome:
    """Run one real command through Cuprum and return its captured outcome.

    Parameters
    ----------
    request : LaunchRequest
        The executable, arguments, stdin, environment and deadline.

    Returns
    -------
    CommandOutcome
        Decoded output and the child's exit status.
    """
    from cuprum import (
        StdinInput,
    )

    result = _build_command(request).run_sync(
        stdin=StdinInput(text=request.stdin),
        context=_execution_context(request.env),
        timeout=request.timeout,
    )
    return CommandOutcome(
        stdout=_translate_newlines(result.stdout),
        stderr=_translate_newlines(result.stderr),
        exit_code=result.exit_code,
    )
