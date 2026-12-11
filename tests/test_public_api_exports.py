"""Snapshot tests pinning the package's public exports."""

from __future__ import annotations

import typing as typ

import cmd_mox

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


def test_public_exports_snapshot(snapshot: SnapshotAssertion) -> None:
    """Pin ``cmd_mox.__all__`` so export changes are deliberate and reviewed."""
    assert list(cmd_mox.__all__) == snapshot, "cmd_mox.__all__ changed without review"


def test_removed_aliases_are_not_public_exports() -> None:
    """The removed aliases stay out of ``__all__``."""
    removed = {"StubCommand", "MockCommand", "SpyCommand"}

    assert removed.isdisjoint(cmd_mox.__all__), (
        "removed aliases must not be public exports"
    )
