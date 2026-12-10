"""Read-only classification of the entries occupying command shim paths.

The module knows both layouts cmd-mox writes: a POSIX symlink to the shared
shim script, and a Windows ``name.cmd`` launcher whose bytes match the
generator exactly. Every platform-dependent input is supplied through
:class:`ShimPlatform`, so classification never reads the interpreter, the
template, or the host platform itself.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import typing as typ

from cmd_mox import _path_utils as path_utils

if typ.TYPE_CHECKING:
    from pathlib import Path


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


@dataclasses.dataclass(frozen=True, slots=True)
class ShimPlatform:
    """Platform-specific shim layout and health oracle.

    Attributes
    ----------
    is_windows : bool
        Whether the Windows ``name.cmd`` layout applies.
    template : pathlib.Path
        Script a healthy POSIX symlink must resolve to.
    launcher_bytes : bytes
        Exact bytes of a healthy Windows launcher; unused on POSIX.
    """

    is_windows: bool
    template: Path
    launcher_bytes: bytes

    def shim_path(self, directory: Path, name: str) -> Path:
        """Return the path this platform uses for *name* in *directory*."""
        return path_utils.shim_launcher_path(
            directory, name, is_windows=self.is_windows
        )


def inspect_shim(directory: Path, name: str, *, platform: ShimPlatform) -> ShimHealth:
    """Classify the entry at *name* without writing to the filesystem.

    Parameters
    ----------
    directory : pathlib.Path
        Existing directory holding generated shims.
    name : str
        Command name represented by the shim.
    platform : ShimPlatform
        Layout and health oracle for the target platform.

    Returns
    -------
    ShimHealth
        Whether the entry is healthy, repairable, or foreign.

    Raises
    ------
    ShimInspectionError
        If an existing Windows launcher cannot be read.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by the Windows inspector
    path = platform.shim_path(directory, name)
    if not os.path.lexists(path):
        return ShimHealth.REPAIRABLE
    if platform.is_windows:
        return _inspect_windows_launcher(path, platform.launcher_bytes)
    return _inspect_posix_link(path, platform.template)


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
