"""Bootstrap helpers for cmd_mox.shim."""

from __future__ import annotations

import contextlib
import importlib
import importlib.util as importlib_util
import sys
import sysconfig
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import ModuleType

_BOOTSTRAP_DONE = False
_INITIAL_SYS_PATH = tuple(sys.path)


def _try_get_stdlib_path() -> str | None:
    """Return the configured stdlib path, or ``None`` if lookup fails.

    Returns
    -------
    str or None
        The configured standard-library directory when available.
    """
    try:
        return sysconfig.get_path("stdlib")
    except (AttributeError, ImportError, KeyError, OSError, ValueError, TypeError):
        return None


_INITIAL_STDLIB_PATH = _try_get_stdlib_path()


@contextlib.contextmanager
def _temporary_sys_path(entries: tuple[str, ...]) -> cabc.Generator[None]:
    """Temporarily replace ``sys.path`` while keeping import caches coherent."""
    original_sys_path = sys.path
    sys.path = list(entries)
    try:
        importlib.invalidate_caches()
        yield
    finally:
        sys.path = original_sys_path
        importlib.invalidate_caches()


def _get_stdlib_path() -> str | None:
    """Return the stdlib path, guarding against invalid configuration.

    Returns
    -------
    str or None
        The standard-library directory, if it can be resolved safely.
    """
    stdlib_path = _try_get_stdlib_path()
    if stdlib_path is not None:
        return stdlib_path

    with _temporary_sys_path(_INITIAL_SYS_PATH):
        return _try_get_stdlib_path() or _INITIAL_STDLIB_PATH


def _create_module_from_file(module_name: str, file_path: Path) -> ModuleType | None:
    """Load a module from *file_path*, or return ``None`` on failure.

    Returns
    -------
    ModuleType or None
        The loaded module when the file has a usable import specification.
    """
    module: ModuleType | None = None
    try:
        if not file_path.is_file():
            return None
        spec = importlib_util.spec_from_file_location(module_name, file_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib_util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except (OSError, ImportError):
            module = None
    except (OSError, ValueError):
        module = None
    return module


def _load_stdlib_platform() -> ModuleType:
    """Return the stdlib platform module, with a regular-import fallback.

    Returns
    -------
    ModuleType
        The platform module loaded from the standard library.
    """
    importlib.invalidate_caches()
    stdlib_path = _get_stdlib_path()

    if stdlib_path:
        platform_path = Path(stdlib_path) / "platform.py"
        module = _create_module_from_file("platform", platform_path)
        if module is not None:
            return module

    return importlib.import_module("platform")


def _should_remove_path_entry(entry: str, package_dir: Path) -> bool:
    """Return whether *entry* shadows the package on the import path.

    Returns
    -------
    bool
        ``True`` when *entry* is an editable-install marker or resolves to
        *package_dir*, otherwise ``False``, including when resolution fails.
    """
    if entry.startswith("__editable__"):
        return True
    # Resolution stats the entry, so a malformed ``sys.path`` member can fail:
    # a symlink loop raises ``RuntimeError`` on Python 3.12 (where pathlib
    # converts ``ELOOP``) and is tolerated from 3.13 onwards, a relative entry
    # whose working directory was deleted raises ``OSError``, and an entry the
    # OS cannot represent raises ``ValueError``. Skipping such an entry keeps
    # it on ``sys.path`` instead of aborting bootstrap.
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        if Path(entry).resolve() == package_dir:
            return True
    return False


def bootstrap_shim_path() -> None:
    """Ensure stdlib modules win over cmd_mox shims."""
    global _BOOTSTRAP_DONE
    if _BOOTSTRAP_DONE:
        return

    package_dir = Path(__file__).resolve().parent
    removed: list[str] = []
    try:
        for entry in list(sys.path):
            if _should_remove_path_entry(entry, package_dir):
                sys.path.remove(entry)
                removed.append(entry)
        sys.path_importer_cache.clear()
        std_platform = _load_stdlib_platform()
        sys.modules["platform"] = std_platform
    finally:
        for entry in reversed(removed):
            sys.path.insert(0, entry)
    _BOOTSTRAP_DONE = True
