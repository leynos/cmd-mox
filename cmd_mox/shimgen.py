"""Generate and maintain the command shims CmdMox runs for mocked commands.

A shim is the executable entry placed on ``PATH`` for a mocked command. On
POSIX it is a symlink named after the command that resolves to
:data:`SHIM_PATH`, the shared script that forwards invocations to the IPC
server. On Windows it is a ``name.cmd`` batch launcher that runs
:data:`SHIM_PATH` with the current interpreter.

:func:`ensure_shim` owns the platform-specific path, health and collision
policy for late registration. A healthy shim is reused, a repairable one is
rewritten, and a foreign entry raises :class:`FileExistsError` rather than
being overwritten. On POSIX a link is healthy only when it resolves to the
template; dangling and foreign-targeted links are repairable. On Windows a
launcher is healthy only when its bytes match the generator exactly; every
other entry, including a symlink, is foreign. :func:`inspect_shim` exposes the
same classification as a read-only query.

:func:`create_shims` is the bulk creator the controller uses to materialise
its shim set when replay starts. It deliberately replaces existing entries
instead of applying :func:`ensure_shim`'s collision policy, because the shim
directory it populates is session-private. :func:`create_shim_symlinks` is a
deprecated alias for :func:`create_shims`.
"""

from __future__ import annotations

import enum
import logging
import os
import sys
import typing as typ
import warnings
from pathlib import Path

from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import ensure_dir_exists
from cmd_mox.fs_retry import DEFAULT_UNLINK_RETRY, retry_unlink

if typ.TYPE_CHECKING:
    import collections.abc as cabc

SHIM_PATH = Path(__file__).with_name("shim.py").resolve()
logger = logging.getLogger(__name__)


class ShimHealth(enum.Enum):
    """Read-only classification of the entry occupying a shim path."""

    HEALTHY = enum.auto()
    """The entry is a shim cmd-mox may reuse without writing."""

    REPAIRABLE = enum.auto()
    """The entry is absent or can be rewritten as a cmd-mox shim."""

    FOREIGN = enum.auto()
    """The entry belongs to someone else and must not be overwritten."""


class ShimInspectionError(OSError):
    """Raised when an existing shim entry cannot be inspected."""


def inspect_shim(
    directory: Path,
    name: str,
    *,
    expected_launcher: bytes,
    template: Path,
) -> ShimHealth:
    """Classify the entry at *name* without writing to the filesystem.

    Parameters
    ----------
    directory : pathlib.Path
        Existing directory holding generated shims.
    name : str
        Command name represented by the shim.
    expected_launcher : bytes
        Exact bytes of a healthy Windows launcher. The POSIX branch ignores
        it, keeping the Windows health oracle injectable for tests.
    template : pathlib.Path
        Script a healthy POSIX symlink must resolve to.

    Returns
    -------
    ShimHealth
        Whether the entry is healthy, repairable, or foreign.

    Raises
    ------
    ShimInspectionError
        If an existing Windows launcher cannot be read.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by the Windows inspector
    path = path_utils.shim_launcher_path(directory, name)
    if not os.path.lexists(path):
        return ShimHealth.REPAIRABLE
    if path_utils.IS_WINDOWS:
        return _inspect_windows_launcher(path, expected_launcher)
    return _inspect_posix_link(path, template)


def _inspect_windows_launcher(launcher: Path, expected: bytes) -> ShimHealth:
    """Classify *launcher* by exact byte comparison with *expected*."""
    if launcher.is_symlink() or not launcher.is_file():
        return ShimHealth.FOREIGN
    try:
        contents = launcher.read_bytes()
    except OSError as exc:
        msg = f"Cannot inspect shim launcher {launcher}"
        raise ShimInspectionError(msg) from exc
    if contents == expected:
        return ShimHealth.HEALTHY
    return ShimHealth.FOREIGN


def _inspect_posix_link(link: Path, template: Path) -> ShimHealth:
    """Classify *link* as a live template link, a repairable link, or foreign."""
    if not link.is_symlink():
        return ShimHealth.FOREIGN
    try:
        if link.exists() and link.resolve() == template:
            return ShimHealth.HEALTHY
    except OSError:
        # A symlink loop cannot be resolved, but replacing the link repairs it.
        return ShimHealth.REPAIRABLE
    return ShimHealth.REPAIRABLE


def _escape_batch_literal(value: str) -> str:
    """Return *value* escaped for safe inclusion inside batch quotes.

    Parameters
    ----------
    value : str
        Literal to escape for a Windows batch command.

    Returns
    -------
    str
        Escaped batch literal.
    """
    escaped = value.replace("^", "^^").replace("%", "%%")
    return escaped.replace('"', '""')


def _validate_not_empty(name: str, error_msg: str) -> None:
    """Raise ``ValueError`` if *name* is empty.

    Raises
    ------
    ValueError
        If *name* is empty.
    """
    if not name:
        raise ValueError(error_msg)


def _validate_not_dot_directories(name: str, error_msg: str) -> None:
    """Disallow ``.`` and ``..`` because they change directory semantics.

    Raises
    ------
    ValueError
        If *name* is ``.`` or ``..``.
    """
    if name in {".", ".."}:
        raise ValueError(error_msg)


def _validate_no_path_separators(name: str, error_msg: str) -> None:
    """Ensure *name* contains no path separators for portability.

    Raises
    ------
    ValueError
        If *name* contains a host or alternate path separator.
    """
    separators = {"/", "\\", os.sep}
    if os.altsep:
        separators.add(os.altsep)
    if any(sep in name for sep in separators):
        raise ValueError(error_msg)


def _validate_no_nul_bytes(name: str, error_msg: str) -> None:
    """Reject names containing NUL bytes to avoid truncation.

    Raises
    ------
    ValueError
        If *name* contains a NUL byte.
    """
    if "\x00" in name:
        raise ValueError(error_msg)


def _validate_command_name(name: str) -> None:
    """Validate *name* as a safe command filename."""
    error_msg = f"Invalid command name: {name!r}"

    validators: list[cabc.Callable[[str, str], None]] = [
        _validate_not_empty,
        _validate_not_dot_directories,
        _validate_no_path_separators,
        _validate_no_nul_bytes,
    ]
    for validator in validators:
        validator(name, error_msg)


def _normalize_command_name(name: str) -> str:
    """Return a comparison key for *name*, folding case on Windows only.

    Other hosts that can mount case-insensitive volumes, such as macOS, keep
    distinct keys here; the duplicate-name guarantee is therefore limited to
    Windows.

    Returns
    -------
    str
        Comparison key for *name*.
    """
    return name.casefold() if path_utils.IS_WINDOWS else name


def validate_command_uniqueness(commands: list[str]) -> None:
    """Ensure *commands* do not collide on a Windows case-insensitive filesystem.

    The key folds case only when :data:`cmd_mox._path_utils.IS_WINDOWS` is
    true. Callers on macOS case-insensitive volumes are not covered, which the
    public documentation states explicitly.

    Parameters
    ----------
    commands : list[str]
        Command names about to be registered or generated together.

    Raises
    ------
    ValueError
        If two command names resolve to the same comparison key.
    """
    seen: set[str] = set()
    for name in commands:
        key = _normalize_command_name(name)
        if key in seen:
            msg = (
                "Duplicate command names detected on a case-insensitive filesystem: "
                f"{name!r}"
            )
            raise ValueError(msg)
        seen.add(key)


def _format_windows_launcher(python_executable: str, shim_path: Path) -> str:
    """Return batch script contents that invoke ``shim.py`` on Windows.

    Parameters
    ----------
    python_executable : str
        Python executable used by the launcher.
    shim_path : pathlib.Path
        Path to the generic shim script.

    Returns
    -------
    str
        Complete Windows batch script.
    """
    escaped_python = _escape_batch_literal(python_executable)
    escaped_shim = _escape_batch_literal(os.fspath(shim_path))
    return (
        "@echo off\n"
        ":: Delayed expansion is disabled to preserve literal exclamation marks in\n"
        ":: user arguments. Enabling it would consume carets during %* expansion,\n"
        ":: changing the argv seen by Python when shims pass arguments through.\n"
        "setlocal ENABLEEXTENSIONS DISABLEDELAYEDEXPANSION\n"
        'set "CMOX_SHIM_COMMAND=%~n0"\n'
        f'"{escaped_python}" "{escaped_shim}" %*\n'
    )


def _expected_windows_launcher_bytes() -> bytes:
    r"""Return the exact bytes written for a Windows ``.cmd`` launcher.

    ``write_text`` with ``newline="\r\n"`` expands every ``\n``, so building
    the expectation the same way keeps the health check byte-for-byte exact.

    Returns
    -------
    bytes
        UTF-8 launcher contents with CRLF delimiters and no BOM.
    """
    contents = _format_windows_launcher(sys.executable, SHIM_PATH)
    return contents.replace("\n", "\r\n").encode("utf-8")


def _validate_launcher_path(launcher: Path) -> None:
    """Validate that *launcher* can be used for a new ``.cmd`` file.

    Raises
    ------
    FileExistsError
        If an existing path is not a regular file.
    """
    if launcher.exists() and not launcher.is_file():
        msg = f"{launcher} already exists and is not a file"
        raise FileExistsError(msg)


def _launcher_unlink_error(path: Path, exc: Exception) -> FileExistsError:
    """Return an exception for an exhausted launcher-removal retry.

    Parameters
    ----------
    path : pathlib.Path
        Launcher that could not be removed.
    exc : Exception
        Final error reported by the removal attempt.

    Returns
    -------
    FileExistsError
        Descriptive error for the caller to raise.
    """
    msg = (
        f"Failed to remove existing launcher {path!r}: {exc}\n"
        "The file may be in use or locked. Please close any "
        "processes using it and try again."
    )
    return FileExistsError(msg)


def _create_windows_shim(
    directory: Path, name: str, *, replace_existing: bool = True
) -> Path:
    """Create a ``.cmd`` launcher for *name* using :mod:`cmd_mox.shim`.

    Parameters
    ----------
    directory : pathlib.Path
        Directory in which to create the launcher.
    name : str
        Command name represented by the launcher.
    replace_existing : bool
        Remove an existing entry before writing. Late registration passes
        ``False`` so an entry created after inspection is never deleted; the
        exclusive write reports it instead.

    Returns
    -------
    pathlib.Path
        Created launcher path.

    """
    launcher = path_utils.shim_launcher_path(directory, name)
    _validate_launcher_path(launcher)
    if replace_existing:
        retry_unlink(
            launcher,
            config=DEFAULT_UNLINK_RETRY,
            logger=logger,
            exc_factory=_launcher_unlink_error,
        )
    _write_windows_launcher(launcher, exclusive=not replace_existing)
    return launcher


def _write_windows_launcher(launcher: Path, *, exclusive: bool = False) -> None:
    """Write *launcher*, removing a partial file when the write fails.

    With *exclusive*, an existing path is never truncated: the write fails
    with :class:`FileExistsError`, leaving the concurrent entry untouched.

    Raises
    ------
    FileExistsError
        If *exclusive* is true and *launcher* already exists.
    OSError
        If the launcher cannot be written; a partial file is removed first.
    """
    data = _expected_windows_launcher_bytes()
    identity: tuple[int, int] | None = None
    try:
        if exclusive:
            with launcher.open("xb") as stream:
                identity = _file_identity(stream)
                stream.write(data)
        else:
            launcher.write_bytes(data)
    except FileExistsError:
        # An exclusive write found a concurrent entry; it is not ours to remove.
        raise
    except OSError:
        # The failed write can leave an empty or truncated launcher behind,
        # which a retry would then reject as a foreign entry.
        _discard_partial_launcher(launcher, identity)
        raise


def _file_identity(handle: typ.BinaryIO) -> tuple[int, int]:
    """Return the device and inode identifying the open *handle*."""
    info = os.fstat(handle.fileno())
    return (info.st_dev, info.st_ino)


def _path_identity(path: Path) -> tuple[int, int]:
    """Return the device and inode currently occupying *path*."""
    info = path.stat()
    return (info.st_dev, info.st_ino)


def _discard_partial_launcher(
    launcher: Path, identity: tuple[int, int] | None = None
) -> None:
    """Remove a partial launcher we still own, logging a refused removal.

    When *identity* is known, the path is removed only while it still names the
    file this attempt created and still holds a prefix of the generated
    launcher. The content check keeps a replacement intact even when the
    filesystem reuses the freed inode number.
    """
    try:
        if identity is not None and not _is_own_partial_launcher(launcher, identity):
            return
        launcher.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to remove partial launcher %s", launcher)


def _is_own_partial_launcher(launcher: Path, identity: tuple[int, int]) -> bool:
    """Return whether *launcher* still holds this attempt's partial write."""
    if _path_identity(launcher) != identity:
        return False
    expected = _expected_windows_launcher_bytes()
    contents = launcher.read_bytes()
    return len(contents) < len(expected) and expected.startswith(contents)


def _create_posix_symlink(directory: Path, name: str) -> Path:
    """Create a POSIX symlink for *name* pointing at :data:`SHIM_PATH`.

    Parameters
    ----------
    directory : pathlib.Path
        Directory in which to create the link.
    name : str
        Command name represented by the link.

    Returns
    -------
    pathlib.Path
        Created symlink path.

    Raises
    ------
    FileExistsError
        If an existing path is not a symlink.
    """
    link = path_utils.shim_launcher_path(directory, name)
    if os.path.lexists(link):
        if not link.is_symlink():
            msg = f"{link} already exists and is not a symlink"
            raise FileExistsError(msg)
        link.unlink()
    link.symlink_to(SHIM_PATH)
    return link


def _validate_shim_directory(directory: Path) -> None:
    """Validate that *directory* exists and is a directory."""
    ensure_dir_exists(directory, name="Shim directory")


def _ensure_shim_template_ready(shim_path: Path) -> None:
    """Validate *shim_path* exists and is executable.

    Raises
    ------
    FileNotFoundError
        If the template does not exist.
    PermissionError
        If the template cannot be made executable.
    """
    if not shim_path.exists():
        msg = f"Shim template not found: {shim_path}"
        raise FileNotFoundError(msg)

    if not os.access(shim_path, os.X_OK):
        try:
            mode = shim_path.stat().st_mode | 0o111
            shim_path.chmod(mode)
        except OSError as exc:  # pragma: no cover - OS specific
            msg = f"Cannot make shim executable: {shim_path}"
            raise PermissionError(msg) from exc


def ensure_shim(directory: Path, name: str) -> Path:
    """Ensure *directory* holds a usable shim for *name*.

    The platform determines both the shim path and what counts as healthy. On
    POSIX the shim is a symlink to :data:`SHIM_PATH`; an existing live link is
    returned unchanged, while a broken link or missing entry is created or
    repaired. On Windows the shim is ``name.cmd``; a regular launcher whose
    bytes match cmd-mox's generator is returned unchanged, and every other
    entry is reported as a collision rather than overwritten.

    Parameters
    ----------
    directory : pathlib.Path
        Existing directory holding generated shims.
    name : str
        Command name represented by the shim.

    Returns
    -------
    pathlib.Path
        Path of the usable shim launcher or symlink.

    Raises
    ------
    ValueError
        If *name* is not a safe command filename.
    FileNotFoundError
        If *directory* or the shim template does not exist.
    PermissionError
        If the shim template cannot be made executable.
    FileExistsError
        If a non-cmd-mox entry already occupies the shim path.
    ShimInspectionError
        If an existing launcher cannot be read.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these caller-visible failures
    _validate_shim_directory(directory)
    _validate_command_name(name)
    path = path_utils.shim_launcher_path(directory, name)
    match _inspect_shim(directory, name):
        case ShimHealth.HEALTHY:
            return path
        case ShimHealth.FOREIGN:
            raise FileExistsError(_collision_message(path))
    _ensure_shim_template_ready(SHIM_PATH)
    return _repair_shim(directory, name)


def _inspect_shim(directory: Path, name: str) -> ShimHealth:
    """Inspect *name* using this module's launcher oracle and template."""
    return inspect_shim(
        directory,
        name,
        expected_launcher=_expected_windows_launcher_bytes(),
        template=SHIM_PATH,
    )


def _collision_message(path: Path) -> str:
    """Describe a foreign entry at *path* for the current platform."""
    if path_utils.IS_WINDOWS:
        return f"{path} already exists and is not a cmd-mox launcher"
    return f"{path} already exists and is not a symlink"


def _repair_shim(directory: Path, name: str) -> Path:
    """Write the shim for a repairable entry, never deleting a concurrent one."""
    if not path_utils.IS_WINDOWS:
        return _create_shim_for_command(directory, name)
    try:
        return _create_shim_for_command(directory, name, replace_existing=False)
    except FileExistsError as exc:
        return _accept_concurrent_launcher(directory, name, exc)


def _accept_concurrent_launcher(
    directory: Path, name: str, exc: FileExistsError
) -> Path:
    """Return a launcher that appeared during the write, or refuse a foreign one."""
    path = path_utils.shim_launcher_path(directory, name)
    if _inspect_shim(directory, name) is ShimHealth.HEALTHY:
        return path
    raise FileExistsError(_collision_message(path)) from exc


def _create_shim_for_command(
    directory: Path, name: str, *, replace_existing: bool = True
) -> Path:
    """Create or replace the platform shim for *name* in *directory*.

    This is the single write dispatcher shared by :func:`create_shims` and
    :func:`ensure_shim`. On Windows an existing file is retried and replaced
    when *replace_existing* is true; otherwise an exclusive write reports it.
    On POSIX a non-symlink entry raises :class:`FileExistsError`.

    Returns
    -------
    pathlib.Path
        Created launcher or symlink path.

    """
    _validate_command_name(name)
    if path_utils.IS_WINDOWS:
        return _create_windows_shim(directory, name, replace_existing=replace_existing)
    return _create_posix_symlink(directory, name)


def create_shims(directory: Path, commands: cabc.Iterable[str]) -> dict[str, Path]:
    """Create shims for the given commands in *directory*.

    Unlike :func:`ensure_shim`, this bulk creator replaces an existing entry.
    The controller calls it to materialise its shim set when replay starts,
    where the directory is session-private and any pre-existing file is stale
    state rather than caller data. Late registration must use
    :func:`ensure_shim` so a foreign entry is preserved and reported. On
    Windows a stale launcher is unlinked and rewritten; on POSIX a non-symlink
    entry still raises :class:`FileExistsError`.

    Parameters
    ----------
    directory:
        Directory where shims will be created. It must already exist.
    commands:
        Command names (e.g. "git", "curl") for which to create shims.

    Returns
    -------
    dict[str, Path]
        The created shim path for each requested command.
    """
    _validate_shim_directory(directory)
    _ensure_shim_template_ready(SHIM_PATH)
    command_list = list(commands)
    validate_command_uniqueness(command_list)
    mapping: dict[str, Path] = {}
    for name in command_list:
        mapping[name] = _create_shim_for_command(directory, name)
    return mapping


def create_shim_symlinks(
    directory: Path, commands: cabc.Iterable[str]
) -> dict[str, Path]:
    """Create shims for *commands* (deprecated alias for :func:`create_shims`).

    .. deprecated::
        Use :func:`create_shims` instead. The old name is inaccurate because
        Windows shims are ``.cmd`` batch launchers rather than symlinks.

    Parameters
    ----------
    directory : pathlib.Path
        Directory where shims will be created. It must already exist.
    commands : collections.abc.Iterable[str]
        Command names for which to create shims.

    Returns
    -------
    dict[str, Path]
        The created shim path for each requested command.

    Warns
    -----
    DeprecationWarning
        Always emitted; call :func:`create_shims` directly to avoid it.
    """
    warnings.warn(
        "create_shim_symlinks is deprecated; use create_shims instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return create_shims(directory, commands)
