"""Utilities for executing real commands during passthrough runs."""

from __future__ import annotations

import dataclasses as dc
import os
import shutil
import subprocess
import typing as typ
from pathlib import Path

from . import _path_utils as path_utils
from .ipc import Invocation, PassthroughRequest, Response

PASSTHROUGH_TIMEOUT_SECONDS = 30.0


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


def _build_search_path(
    merged_path: str | None,
    lookup_path: str,
    shim_dir: Path | None,
) -> str:
    """Build a search PATH excluding the shim directory.

    Parameters
    ----------
    merged_path : str or None
        Existing PATH entries to prepend.
    lookup_path : str
        Additional lookup entries.
    shim_dir : pathlib.Path or None
        Directory to exclude from the resulting search path.

    Returns
    -------
    str
        Ordered, de-duplicated path entries separated for the host platform.
    """
    shim_identity = (
        path_utils.normalize_path_string(os.fspath(shim_dir))
        if shim_dir is not None
        else None
    )
    raw_entries: list[str] = []
    if merged_path:
        raw_entries.extend(merged_path.split(os.pathsep))
    raw_entries.extend(lookup_path.split(os.pathsep))

    path_parts: list[str] = []
    seen: set[str] = set()

    for raw_entry in raw_entries:
        entry = raw_entry.strip()
        if not entry:
            continue
        identity = path_utils.normalize_path_string(entry)
        if shim_identity and identity == shim_identity:
            continue
        if identity in seen:
            continue
        seen.add(identity)
        path_parts.append(entry)

    return os.pathsep.join(path_parts)


@dc.dataclass(frozen=True, slots=True)
class PassthroughOptions:
    """Process-specific inputs for one passthrough launch.

    Attributes
    ----------
    shim_dir : pathlib.Path or None
        Directory holding the active shims, excluded from child lookup.
    override : str or None
        Explicit real executable selected by the shim environment.
    cuprum_available : bool
        Whether the interpreter can launch through Cuprum.
    """

    shim_dir: Path | None
    override: str | None
    cuprum_available: bool = True


def run_passthrough(
    invocation: Invocation,
    directive: PassthroughRequest,
    *,
    options: PassthroughOptions,
) -> Response:
    """Resolve and run a real command requested by a passthrough spy.

    The shim directory is removed from both lookup and child ``PATH`` so the
    real launch cannot invoke the same shim recursively.

    Parameters
    ----------
    invocation : Invocation
        The command, arguments, stdin and caller environment.
    directive : PassthroughRequest
        The original lookup path, expectation overrides and child timeout.
    options : PassthroughOptions
        Shim directory, executable override and selected launch backend.

    Returns
    -------
    Response
        The real command outcome or a command resolution error.
    """
    env = prepare_environment(
        directive.lookup_path, directive.extra_env, invocation.env
    )
    env["PATH"] = _build_search_path(
        env["PATH"], directive.lookup_path, options.shim_dir
    )
    resolved = resolve_command_with_override(
        invocation.command, env["PATH"], options.override
    )
    if isinstance(resolved, Response):
        return resolved
    return execute_command(
        resolved,
        invocation,
        env,
        LaunchOptions(
            timeout=directive.timeout, cuprum_available=options.cuprum_available
        ),
    )


def _translate_launch_failure(
    exc: BaseException, command: str, env: dict[str, str], timeout: float
) -> Response:
    """Translate a launch failure to the shim's exit-code contract.

    Both timeout types map to 124: Cuprum raises its own ``TimeoutExpired`` (a
    ``TimeoutError``), and the system-Python fallback raises
    ``subprocess.TimeoutExpired``, which is *not* a ``TimeoutError``. A missing
    program maps to 127, and any other failure to 126, so the shim always emits
    a ``Response`` and never a traceback.

    Returns
    -------
    Response
        The conventional error response for ``exc``.
    """
    match exc:
        case TimeoutError() | subprocess.TimeoutExpired():
            # ``%g`` keeps sub-second timeouts legible (0.5 -> "0.5") while
            # sparing whole numbers a spurious ".0" suffix (5.0 -> "5").
            duration = typ.cast("float", getattr(exc, "timeout", timeout))
            return Response(
                stderr=f"{command}: timeout after {duration:g} seconds",
                exit_code=124,
                env=dict(env),
            )
        case FileNotFoundError():
            return Response(
                stderr=f"{command}: not found", exit_code=127, env=dict(env)
            )
        case PermissionError():
            return Response(stderr=f"{command}: {exc}", exit_code=126, env=dict(env))
        case OSError():
            return Response(
                stderr=f"{command}: execution failed: {exc}",
                exit_code=126,
                env=dict(env),
            )
        case _:
            return Response(
                stderr=f"{command}: unexpected error: {exc}",
                exit_code=126,
                env=dict(env),
            )


@dc.dataclass(frozen=True, slots=True)
class LaunchOptions:
    """Execution options shared by every passthrough launch.

    Attributes
    ----------
    timeout : float
        Deadline in seconds for the launch.
    cuprum_available : bool
        Whether to launch through Cuprum. The shim sets this from
        ``_cuprum_execution.warm``; ``False`` runs the standard-library
        fallback. Bundling it with the timeout keeps ``execute_command`` to a
        small argument list and threads the launch-backend decision without a
        re-import.
    """

    timeout: float
    cuprum_available: bool = True


def execute_command(
    resolved_path: Path,
    invocation: Invocation,
    env: dict[str, str],
    options: LaunchOptions,
) -> Response:
    """Execute *resolved_path* using *invocation* parameters and *options*.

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
    options : LaunchOptions
        The deadline and the launch-backend availability flag.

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
        timeout=options.timeout,
        cuprum_available=options.cuprum_available,
    )
    try:
        outcome = _cuprum_execution.run_command(request)
    except (
        TimeoutError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
        PermissionError,
        OSError,
        Exception,  # ruff: ignore[catch-exception-or-base-exception] - passthrough boundary: the shim must always emit a Response, never a traceback
    ) as exc:
        return _translate_launch_failure(exc, invocation.command, env, options.timeout)
    return Response(
        stdout=outcome.stdout,
        stderr=outcome.stderr,
        exit_code=outcome.exit_code,
        env=dict(env),
    )
