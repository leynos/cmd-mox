"""Environment manipulation helpers for CmdMox."""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import typing as typ
from pathlib import Path

from . import _path_utils as path_utils
from ._validators import validate_positive_finite_timeout
from .errors import MissingEnvironmentError
from .fs_retry import robust_rmtree

_MAX_PATH_THRESHOLD: typ.Final[int] = 240

logger = logging.getLogger(__name__)

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc
    import types

CMOX_IPC_SOCKET_ENV = "CMOX_IPC_SOCKET"
CMOX_IPC_TIMEOUT_ENV = "CMOX_IPC_TIMEOUT"  # server/shim communication timeout
CMOX_REAL_COMMAND_ENV_PREFIX = "CMOX_REAL_COMMAND_"


class _UnsetTimeout:
    """Distinguish an omitted timeout from an invalid explicit None."""


_UNSET_TIMEOUT = _UnsetTimeout()


class _AbsentKey:
    """Sentinel marking an environment key that was absent on entry."""


_ABSENT_KEY = _AbsentKey()


class _UnicodeBuffer(typ.Protocol):
    """Small surface used from ``ctypes.create_unicode_buffer``."""

    value: str


class _Win32Function(typ.Protocol):
    """Callable Win32 function pointer with configurable ctypes metadata."""

    argtypes: tuple[object, ...]
    restype: object

    def __call__(self, path: str, buffer: _UnicodeBuffer, size: int) -> int:
        """Invoke the Win32 function on *path*, filling *buffer* up to *size*."""


class _Kernel32(typ.Protocol):
    """Subset of ``kernel32`` needed to resolve short Windows paths."""

    GetShortPathNameW: _Win32Function


class _CtypesModule(typ.Protocol):
    """Typed subset of ``ctypes`` used by the Windows path-shortening helper."""

    def WinDLL(self, name: str, *, use_last_error: bool) -> _Kernel32:  # ruff: ignore[non-lowercase-function-name] - the protocol mirrors the external Windows API casing
        """Load the named Windows DLL, optionally tracking its last error."""

    def get_last_error(self) -> int:
        """Return the calling thread's last Win32 error code."""

    def FormatError(self, code: int) -> str:  # ruff: ignore[non-lowercase-function-name] - the protocol mirrors the external Windows API casing
        """Return the system message text for a Win32 error code."""

    def create_unicode_buffer(self, init_or_size: int) -> _UnicodeBuffer:
        """Allocate a mutable wide-character buffer of the given size."""


def _path_identity(path: Path | None) -> str | None:
    """Return a comparable representation of *path*, or ``None`` if unset.

    Returns
    -------
    str or None
        The normalized path string, or ``None`` when *path* is ``None``.
    """
    return None if path is None else path_utils.normalize_path(path)


def _should_shorten_path(raw_path: Path) -> bool:
    """Return True if *raw_path* risks exceeding the Windows MAX_PATH limit.

    Returns
    -------
    bool
        ``True`` on Windows when the path length reaches the MAX_PATH
        threshold; always ``False`` elsewhere.
    """
    return (
        len(os.fspath(raw_path)) >= _MAX_PATH_THRESHOLD
        if path_utils.IS_WINDOWS
        else False
    )


def _get_short_path(path: Path) -> Path | None:
    """Return the short (8.3) variant for *path*, or ``None`` if unavailable.

    Returns
    -------
    Path or None
        The 8.3 short path, or ``None`` off Windows and when the filesystem
        declines to supply one.

    Raises
    ------
    OSError
        If ``GetShortPathNameW`` fails for a reason other than a missing or
        disabled short-path alias.
    """
    if not path_utils.IS_WINDOWS:
        return None

    # Importing ctypes lazily keeps non-Windows interpreters free of win32
    # specifics and avoids attribute errors in environments without WinDLL.
    import ctypes
    from ctypes import wintypes

    ctypes_module = ctypes
    kernel32 = ctypes_module.WinDLL("kernel32", use_last_error=True)
    get_short_path_name = kernel32.GetShortPathNameW
    get_short_path_name.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    )
    get_short_path_name.restype = wintypes.DWORD

    raw = os.fspath(path)
    # Provide an initial buffer large enough for typical conversions while
    # still growing dynamically for pathological cases.
    buffer_len = max(len(raw) + 1, 260)

    while True:
        buffer = ctypes_module.create_unicode_buffer(buffer_len)
        result = get_short_path_name(raw, buffer, buffer_len)
        if result == 0:
            error = ctypes_module.get_last_error()
            # Error codes of 0/2/3 imply the filesystem declined to provide a
            # short path (either because it does not exist yet or the volume
            # disabled 8.3 aliases). Falling back to the original path keeps
            # CmdMox functional even without short-path support.
            if error in {0, 2, 3}:
                return None
            raise OSError(ctypes_module.FormatError(error))
        if result >= buffer_len:
            buffer_len = result + 1
            continue
        return Path(buffer.value)


def _maybe_shorten_windows_path(path: Path) -> Path:
    """Return a MAX_PATH-safe variant of *path* when running on Windows.

    Returns
    -------
    Path
        The 8.3 short path when one is available, otherwise *path* unchanged.
    """
    if not path_utils.IS_WINDOWS or not _should_shorten_path(path):
        return path

    short_path = _get_short_path(path)
    return short_path if short_path is not None else path


def _restore_env(orig_env: dict[str, str]) -> None:
    """Reset ``os.environ`` to the snapshot stored in ``orig_env``."""
    os.environ.clear()
    os.environ.update(orig_env)


def _ensure_windows_pathext(original: dict[str, str]) -> None:
    """Guarantee that ``.CMD`` entries are available in ``PATHEXT`` on Windows."""
    if not path_utils.IS_WINDOWS:
        return

    pathext = original.get("PATHEXT", "")
    if not pathext:
        os.environ["PATHEXT"] = os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"])
        return

    parts = [part.strip() for part in pathext.split(os.pathsep) if part.strip()]
    if ".CMD" not in {part.upper() for part in parts}:
        parts.append(".CMD")
    os.environ["PATHEXT"] = os.pathsep.join(parts)


# Maps ``EnvironmentManager`` attribute names to their user-facing label and
# whether the value must resolve to an existing directory.
ENV_ATTR_RULES: dict[str, tuple[str, bool]] = {
    "shim_dir": ("Replay shim directory", True),
    "socket_path": ("Replay socket path", False),
}


def validate_env_attr(env: EnvironmentManager, attr: str) -> str | None:
    """Return an error message when *attr* is invalid, otherwise ``None``.

    Parameters
    ----------
    env : EnvironmentManager
        Manager whose replay attributes are being validated.
    attr : str
        Name of the attribute to validate.

    Returns
    -------
    str or None
        A description of why *attr* is unusable, or ``None`` when valid.
    """
    label, requires_dir = ENV_ATTR_RULES.get(
        attr, (f"Replay {attr.replace('_', ' ')}", False)
    )
    value = getattr(env, attr, None)

    if requires_dir:
        try:
            ensure_dir_exists(
                value,
                name=label,
                error_type=MissingEnvironmentError,
                missing_message=f"{label} is missing",
            )
        except MissingEnvironmentError as exc:
            return str(exc)
        return None

    if value is None:
        return f"{label} is missing"

    return None


def ensure_dir_exists(
    path: os.PathLike[str] | str | Path | None,
    *,
    name: str,
    error_type: type[Exception] = FileNotFoundError,
    missing_message: str | None = None,
) -> Path:
    """Return *path* as a ``Path`` when it refers to an existing directory.

    Normalizes path validation so callers raise consistent, descriptive errors
    when environment directories disappear or are misconfigured.

    Returns
    -------
    Path
        The resolved existing directory.
    """
    if path is None:
        msg = missing_message or f"{name} is missing"
        raise error_type(msg)

    directory = Path(path)
    if not directory.exists():
        msg = f"{name} does not exist: {directory}"
        raise error_type(msg)
    if not directory.is_dir():
        msg = f"{name} is not a directory: {directory}"
        raise error_type(msg)
    return directory.resolve()


type CleanupError = tuple[str, BaseException]


class EnvironmentManager:
    """Manage temporary environment modifications for CmdMox.

    The manager is not re-entrant; nested usage is unsupported and will raise
    ``RuntimeError``. This keeps the restore logic simple and prevents
    inadvertent environment leakage. The active-manager marker is thread-local,
    so nesting detection checks the current thread.

    Attributes
    ----------
    shim_dir : Path or None
        Temporary directory for generated shims; ``None`` before entry.
        ``__enter__`` creates the directory, and ``CmdMox.replay()`` creates
        launchers for registered commands. On POSIX,
        ``shim_dir / "<command_name>"`` is an executable shim; on Windows,
        the launcher is ``shim_dir / "<command_name>.cmd"``. Both record
        invocations when called by absolute path, provided the invoking
        process passes ``CMOX_IPC_SOCKET`` and can access its endpoint. Shim
        command names are resolved through ``PATH``; the running shim locates
        the IPC endpoint through ``CMOX_IPC_SOCKET`` rather than ``PATH``.
    socket_path : Path or None
        IPC endpoint path exported for shims after entry; ``None`` before
        entry.
    ipc_timeout : float or None
        Optional override for shim/server communication timeouts, in seconds.
        ``None`` means no explicit override is exported.
    original_environment : dict[str, str]
        Environment snapshot captured on entry and restored on exit. The
        property returns an empty dictionary outside an active environment.
    """

    # Track the active manager per thread to avoid cross-thread interference.
    _state: typ.ClassVar[threading.local] = threading.local()

    @classmethod
    def get_active_manager(cls) -> EnvironmentManager | None:
        """Return the active manager for the current thread, if any.

        Returns
        -------
        EnvironmentManager or None
            The manager active in the current thread.
        """
        return getattr(cls._state, "active_manager", None)

    @classmethod
    def reset_active_manager(cls) -> None:
        """Clear any active manager for the current thread."""
        cls._state.active_manager = None

    @classmethod
    def _set_active_manager(cls, mgr: EnvironmentManager) -> None:
        """Record *mgr* as active for the current thread."""
        cls._state.active_manager = mgr

    def __init__(self, *, prefix: str = "cmdmox-") -> None:
        """Create an inactive manager whose temporary directory uses *prefix*."""
        self._orig_env: dict[str, str] | None = None
        self.shim_dir: Path | None = None
        self.socket_path: Path | None = None
        self.ipc_timeout: float | None = None
        self._created_dir: Path | None = None
        self._prefix = prefix

    def __enter__(self) -> EnvironmentManager:
        """Set up the temporary environment.

        Returns
        -------
        EnvironmentManager
            This manager instance.

        Raises
        ------
        RuntimeError
            If a manager is already active in the current thread, whether another
            manager or re-entry of this instance before its context has exited.
        """
        cls = type(self)
        if self._orig_env is not None or cls.get_active_manager() is not None:
            msg = "EnvironmentManager cannot be nested"
            raise RuntimeError(msg)
        cls._set_active_manager(self)
        self._orig_env = os.environ.copy()
        shim_dir = Path(tempfile.mkdtemp(prefix=self._prefix))
        shim_dir = _maybe_shorten_windows_path(shim_dir)
        self.shim_dir = shim_dir
        self._created_dir = self.shim_dir
        os.environ["PATH"] = os.pathsep.join([
            str(self.shim_dir),
            self._orig_env.get("PATH", ""),
        ])
        _ensure_windows_pathext(self._orig_env)
        self.socket_path = self.shim_dir / "ipc.sock"
        self.export_ipc_environment()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        """Restore the original environment and clean up."""
        cleanup_errors: list[CleanupError] = []

        try:
            if self._orig_env is not None:
                _restore_env(self._orig_env)
        except OSError as error:
            cleanup_errors.append((f"Environment restoration failed: {error}", error))
        finally:
            self._orig_env = None
            self.ipc_timeout = None
            type(self).reset_active_manager()
            self._cleanup_temporary_directory(cleanup_errors)
        self._handle_cleanup_errors(cleanup_errors, exc_type)

    def _owned_temp_dir(self) -> Path | None:
        """Return the current shim directory only if we created it."""
        if self.shim_dir is None or self._created_dir is None:
            return None
        if _path_identity(self._created_dir) != _path_identity(self.shim_dir):
            return None
        return self.shim_dir

    def _cleanup_temporary_directory(self, cleanup_errors: list[CleanupError]) -> None:
        """Release ownership even if directory removal fails."""
        try:
            owned = self._owned_temp_dir()
            if owned is not None:
                if owned.exists():
                    robust_rmtree(owned, logger=logger)
            elif self.shim_dir is not None and self._created_dir is not None:
                logger.warning(
                    "Skipping cleanup for original temporary directory %s because "
                    "shim_dir now points to %s; leftover directories may remain.",
                    self._created_dir,
                    self.shim_dir,
                )
                self.shim_dir = None
        except OSError as error:
            cleanup_errors.append((f"Directory cleanup failed: {error}", error))
        finally:
            self._created_dir = None

    @staticmethod
    def _handle_cleanup_errors(
        cleanup_errors: list[CleanupError],
        exc_type: type[BaseException] | None,
    ) -> None:
        """Log and potentially raise aggregated cleanup errors.

        Raises
        ------
        RuntimeError
            If cleanup failed and no exception is already propagating.
        """
        if cleanup_errors:
            messages = [msg for msg, _ in cleanup_errors]
            error_msg = "; ".join(messages)
            logger.error("EnvironmentManager cleanup encountered errors: %s", error_msg)
            # Only raise if we're not already handling an exception
            if exc_type is None:
                primary_exc = cleanup_errors[0][1]
                msg = f"Cleanup failed: {error_msg}"
                raise RuntimeError(msg) from primary_exc

    @property
    def original_environment(self) -> dict[str, str]:
        """The unmodified environment prior to ``__enter__``."""
        return self._orig_env or {}

    def export_ipc_environment(
        self, *, timeout: float | _UnsetTimeout = _UNSET_TIMEOUT
    ) -> None:
        """Expose IPC configuration variables for active shims.

        Raises
        ------
        TypeError
            If ``timeout`` is neither a real number nor the unset sentinel.
        ValueError
            If an explicit ``timeout`` is non-finite or not strictly positive.
        RuntimeError
            If called before the manager has entered its environment.
        """  # ruff: ignore[extraneous-docstring-exception] - timeout validation propagates the documented TypeError and ValueError.
        if self.socket_path is None:
            msg = "Cannot export IPC settings before entering the environment"
            raise RuntimeError(msg)

        os.environ[CMOX_IPC_SOCKET_ENV] = str(self.socket_path)

        if timeout is None:
            msg = "timeout must be a real number"
            raise TypeError(msg)
        if not isinstance(timeout, _UnsetTimeout):
            validate_positive_finite_timeout(timeout)
            self.ipc_timeout = timeout
        if self.ipc_timeout is None:
            os.environ.pop(CMOX_IPC_TIMEOUT_ENV, None)
            return

        os.environ[CMOX_IPC_TIMEOUT_ENV] = str(self.ipc_timeout)


@contextlib.contextmanager
def temporary_env(mapping: dict[str, str]) -> cabc.Generator[None]:
    """Temporarily apply environment variables from *mapping*.

    Only the keys named in *mapping* are restored when the context exits; any
    unrelated additions or deletions made inside the context survive. An empty
    mapping therefore leaves the environment unchanged.

    The context manager provides no thread isolation. Same-key contexts that
    overlap and exit out of order restore an undefined value for that key.

    Notes
    -----
    If applying an entry fails, entries already applied are rolled back before
    the error leaves the context.
    """
    saved: dict[str, str | _AbsentKey] = {
        key: os.environ.get(key, _ABSENT_KEY) for key in mapping
    }
    try:
        os.environ.update(mapping)
        yield
    finally:
        for key in reversed(list(saved)):
            match saved[key]:
                case _AbsentKey():
                    os.environ.pop(key, None)
                case str() as value:
                    os.environ[key] = value
