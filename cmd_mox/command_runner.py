"""Utilities for executing real commands during passthrough runs."""

from __future__ import annotations

import os
import shutil
import subprocess
import typing as typ
from pathlib import Path

from .ipc import Invocation, Response

if typ.TYPE_CHECKING:  # pragma: no cover - used for type hints
    from .environment import EnvironmentManager


class CommandRunner:
    """Hold the passthrough timeout and the managed environment.

    CmdMox launches real commands in the shim, not in the pytest process, so
    this class no longer runs a command itself. It carries the timeout the
    controller puts in each ``PassthroughRequest``; the launch belongs to
    :func:`execute_command`.
    """

    def __init__(self, env_mgr: EnvironmentManager, *, timeout: float = 30.0) -> None:
        """Store the environment manager and the subprocess timeout."""
        self._env_mgr = env_mgr
        self._timeout = timeout

    @property
    def timeout(self) -> float:
        """The configured subprocess timeout."""
        return self._timeout


def validate_override_path(command: str, override: str) -> Path | Response:
    """Validate that an override path points to an executable file.

    Returns
    -------
    pathlib.Path or Response
        The resolved executable path, or an error response when validation
        fails.
    """
    resolved = Path(override)
    if not resolved.is_absolute():
        resolved = resolved.resolve()
    if not resolved.exists():
        return Response(stderr=f"{command}: not found", exit_code=127)
    if not resolved.is_file():
        return Response(stderr=f"{command}: invalid executable path", exit_code=126)
    if not os.access(resolved, os.X_OK):
        return Response(stderr=f"{command}: not executable", exit_code=126)
    return resolved


def resolve_command_path(command: str, path: str) -> Path | Response:
    """Locate *command* within *path*.

    Returns
    -------
    pathlib.Path or Response
        The executable path, or an error response when it cannot be resolved.
    """
    command_path = Path(command)
    if command_path.is_absolute():
        return validate_override_path(command, str(command_path))

    real = shutil.which(command, path=path)
    if real is None:
        return Response(stderr=f"{command}: not found", exit_code=127)

    return validate_override_path(command, real)


def resolve_command_with_override(
    command: str, path: str, override: str | None
) -> Path | Response:
    """Resolve *command*, honouring shim override environment variables.

    Returns
    -------
    pathlib.Path or Response
        The selected executable path, or an error response.
    """
    if override:
        return validate_override_path(command, override)
    return resolve_command_path(command, path)


def prepare_environment(
    original_path: str, extra_env: dict[str, str], invocation_env: dict[str, str]
) -> dict[str, str]:
    """Merge original PATH, invocation env, and extra env overrides.

    Returns
    -------
    dict[str, str]
        A new mapping where extra overrides take precedence.
    """
    return {"PATH": original_path} | invocation_env | extra_env


def execute_command(  # ruff: ignore[too-many-arguments] - keyword-only execution context; splitting would fragment the shim's translation boundary
    resolved_path: Path,
    invocation: Invocation,
    env: dict[str, str],
    *,
    timeout: float,
    cuprum_available: bool = True,
) -> Response:
    """Execute *resolved_path* using *invocation* parameters.

    The real launch runs through Cuprum, the repository's preferred external
    command execution abstraction; :mod:`cmd_mox._cuprum_execution` performs
    that launch. This function keeps the translation to the shim's exit-code
    contract, because it owns the response the shim emits.

    Parameters
    ----------
    resolved_path : pathlib.Path
        Absolute executable path the shim resolved.
    invocation : Invocation
        Invocation supplying arguments and standard input.
    env : dict[str, str]
        Fully merged child environment.
    timeout : float
        Deadline in seconds for the launch.
    cuprum_available : bool, optional
        Whether to launch through Cuprum. The shim passes the flag it got from
        ``_cuprum_execution.warm``; ``False`` runs the standard-library
        fallback. Defaults to ``True`` for direct callers that have not warmed.

    Returns
    -------
    Response
        The captured command output and exit status.
    """
    # Imported lazily: Cuprum's import is far more expensive than the launch it
    # performs, and this module is imported by the shim that answers every
    # mocked interaction. Only the passthrough branch should pay for it.
    from . import _cuprum_execution

    request = _cuprum_execution.LaunchRequest(
        executable=resolved_path,
        arguments=invocation.args,
        stdin=invocation.stdin,
        env=env,
        timeout=timeout,
    )
    try:
        outcome = _cuprum_execution.run_command(
            request, cuprum_available=cuprum_available
        )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        # Both timeout types must map to 124. Cuprum raises its own
        # ``TimeoutExpired`` (a ``TimeoutError``); the system-Python fallback
        # raises ``subprocess.TimeoutExpired``, which is *not* a ``TimeoutError``
        # and would otherwise be caught as a generic failure and reported 126.
        # ``%g`` keeps sub-second timeouts legible (0.5 -> "0.5") while
        # sparing whole numbers a spurious ".0" suffix (5.0 -> "5").
        timeout = typ.cast("float", getattr(exc, "timeout", timeout))
        return Response(
            stderr=f"{invocation.command}: timeout after {timeout:g} seconds",
            exit_code=124,
            env=dict(env),
        )
    except FileNotFoundError:
        return Response(
            stderr=f"{invocation.command}: not found", exit_code=127, env=dict(env)
        )
    except PermissionError as exc:
        return Response(
            stderr=f"{invocation.command}: {exc}", exit_code=126, env=dict(env)
        )
    except OSError as exc:
        return Response(
            stderr=f"{invocation.command}: execution failed: {exc}",
            exit_code=126,
            env=dict(env),
        )
    except Exception as exc:  # ruff: ignore[blind-except] - passthrough boundary: the shim must always emit a Response, never a traceback
        return Response(
            stderr=f"{invocation.command}: unexpected error: {exc}",
            exit_code=126,
            env=dict(env),
        )
    return Response(
        stdout=outcome.stdout,
        stderr=outcome.stderr,
        exit_code=outcome.exit_code,
        env=dict(env),
    )
