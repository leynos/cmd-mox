"""Shared lifecycle error message formatting for the CmdMox controller."""

from __future__ import annotations


def append_lifecycle_hint(hint: str | None, message: str) -> str:
    """Append *hint* to a lifecycle error message when one is configured."""
    if hint is None:
        return message
    return f"{message}; {hint}"
