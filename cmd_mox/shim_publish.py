"""Publish and replace Windows shim launchers on disk.

Late registration must never replace an entry another writer created. The
launcher bytes are written to a private temporary file and published under the
final name without replacing an existing destination. Bulk creation keeps its
replace-on-create contract through :func:`write_launcher`.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)
_LAUNCHER_TEMP_PREFIX = ".cmdmox-"


def publish_launcher(
    directory: Path, launcher: Path, data: bytes, *, is_windows: bool
) -> Path:
    """Publish *data* at *launcher* without replacing an existing entry.

    The bytes are written to a private temporary file and published under the
    final name. Publication fails with :class:`FileExistsError` when another
    writer created the path in the meantime, so a partial launcher is never
    visible at the final path and no cleanup touches an entry this attempt does
    not own. The temporary name is bounded in length so a long command name
    cannot exceed the filesystem's component limit.

    Parameters
    ----------
    directory : pathlib.Path
        Directory that holds *launcher*; the temporary file is created there
        so publication stays within one filesystem.
    launcher : pathlib.Path
        Final launcher path.
    data : bytes
        Complete launcher contents.
    is_windows : bool
        Whether the Windows rename fallback is available.

    Returns
    -------
    pathlib.Path
        Published launcher path.

    Raises
    ------
    FileExistsError
        If *launcher* already exists.
    OSError
        If the launcher cannot be written or published.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by publication helpers
    descriptor, temp_name = tempfile.mkstemp(
        dir=directory, prefix=_LAUNCHER_TEMP_PREFIX, suffix=".tmp"
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        _link_launcher(temp, launcher, is_windows=is_windows)
    finally:
        discard_file(temp, "temporary launcher")
    return launcher


def _link_launcher(temp: Path, launcher: Path, *, is_windows: bool) -> None:
    """Publish *temp* at *launcher* without replacing an existing entry.

    Hard links are unavailable on FAT and exFAT volumes. On Windows
    :meth:`pathlib.Path.rename` is the fallback and refuses an existing
    destination.

    Raises
    ------
    FileExistsError
        If *launcher* already exists.
    OSError
        If neither publishing mechanism can create *launcher*.
    """
    try:
        os.link(temp, launcher)
    except FileExistsError:
        raise
    except OSError:
        if not is_windows:
            raise
        temp.rename(launcher)


def write_launcher(launcher: Path, data: bytes) -> None:
    """Replace *launcher* with *data*, removing a partial file on failure."""
    try:
        launcher.write_bytes(data)
    except OSError:
        # The failed write can leave an empty or truncated launcher behind,
        # which a retry would then reject as a foreign entry.
        discard_file(launcher, "partial launcher")
        raise


def discard_file(path: Path, description: str) -> None:
    """Remove *path*, logging a refused removal with *description*."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to remove %s %s", description, path)
