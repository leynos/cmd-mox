"""Shared scriptable fakes for the named-pipe transport tests.

The fakes are split into cohesive modules:
:mod:`~cmd_mox.unittests._win32_fakes` provides the ``pywin32`` module doubles,
and :mod:`~cmd_mox.unittests._named_pipe_backend_fakes` wires them into the
transport's backend port and supplies the per-test fixtures. This module
re-exports both so existing test imports keep working.
"""

from __future__ import annotations

from ._named_pipe_backend_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures and helpers
    FakeNamedPipeBackend,
    PatchWin32,
    build_state,
    closed_pipe_handles,
    fake_backend_fixture,
    patch_win32_fixture,
    windows_platform_fixture,
)
from ._win32_fakes import (  # ruff: ignore[unused-import] - re-exported test doubles
    UNEXPECTED_WINERROR,
    FakeEventHandle,
    FakeOverlapped,
    FakePyWinTypes,
    FakeWin32Event,
    FakeWin32File,
    FakeWin32Pipe,
    FakeWinError,
    IoCall,
    ScriptedRead,
    ScriptedWrite,
    resolve_scripted,
)
