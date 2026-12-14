"""Shared stand-ins for the Windows transport the IPC client runs on.

The client's named-pipe helpers run on any platform once the platform flag is
faked and the backend factory returns a scripted fake. The Windows unit-test
modules share one substitution instead of repeating it, and the fake is the
same :class:`~cmd_mox.unittests._named_pipe_fakes.FakeNamedPipeBackend` the
server suites use, so both endpoints are exercised against one backend model.
"""

from __future__ import annotations

import typing as typ

from cmd_mox.ipc import client
from cmd_mox.unittests._named_pipe_fakes import (
    FakeNamedPipeBackend,
    FakeWin32File,
    FakeWin32Pipe,
)
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported test double
    FakeWinError as DummyPipeError,
)

if typ.TYPE_CHECKING:
    import pytest

TIMEOUT_MESSAGE = "IPC client operation timed out"


# ``DummyPipeError`` is a from-import alias of ``FakeWinError`` above: the client
# catches and re-raises through ``backend.error``, and the fake backend raises
# ``FakeWinError`` from every scripted failure, so one class on both sides lets
# a scripted ``ERROR_MORE_DATA`` or ``ERROR_BROKEN_PIPE`` be recognised exactly
# as the real ``pywintypes.error`` would be.


def build_fake_backend(
    *,
    win32file: FakeWin32File | None = None,
    win32pipe: FakeWin32Pipe | None = None,
) -> FakeNamedPipeBackend:
    """Build a scripted backend for the client to run against.

    Parameters
    ----------
    win32file:
        Optional fake ``win32file`` scripting opens, writes, and reads.
    win32pipe:
        Optional fake ``win32pipe`` scripting waits and mode changes.

    Returns
    -------
    FakeNamedPipeBackend
        The scripted backend the client will run against. Its ``error`` type
        is :class:`FakeWinError`, the type every scripted failure raises.
    """
    return FakeNamedPipeBackend(win32file=win32file, win32pipe=win32pipe)


def install_backend(
    monkeypatch: pytest.MonkeyPatch,
    backend: FakeNamedPipeBackend | None = None,
) -> FakeNamedPipeBackend:
    """Fake the platform and point the client's backend factory at *backend*.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to install, and later undo, each substitution.
    backend : FakeNamedPipeBackend or None, optional
        The scripted backend to install, defaulting to a fresh one.

    Returns
    -------
    FakeNamedPipeBackend
        The backend the client will now build.
    """
    installed = backend or build_fake_backend()
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(client, "_create_backend", lambda: installed)
    return installed
