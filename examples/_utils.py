"""Shared helpers for the runnable examples."""

from __future__ import annotations

import os
import shutil


def resolve_command(name: str) -> str:
    """Return a resolved path for *name*, falling back to *name* when unavailable.

    Returns
    -------
    str
        The resolved executable path, or ``name`` when it is not on ``PATH``.
    """
    if resolved := shutil.which(name):
        return resolved
    if os.name == "nt" and not name.lower().endswith(".cmd"):
        return shutil.which(f"{name}.cmd") or name
    return name
