"""Fixtures used by system-level tests.

Use ``short_unix_socket_path`` for tests that bind AF_UNIX sockets, for example
``def test_server(short_unix_socket_path: Path)``. The fixture keeps socket
names below the platform's path-length limit.
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cmd_mox.environment import EnvironmentManager

import pytest

from cmd_mox import pytest_plugin
from cmd_mox.controller import Phase
from cmd_mox.pytest_plugin import _CmdMoxManager
from tests.helpers.pytest_plugin_stubs import (
    StubMox,
    StubMoxBehaviorConfig,
    StubRequest,
)

_MAX_UNIX_SOCKET_PATH_BYTES = 100


def _short_socket_temp_root() -> pathlib.Path:
    """Find a writable temporary root that leaves room for an AF_UNIX name.

    Returns
    -------
    pathlib.Path
        A writable directory where generated socket paths stay below the
        platform limit.

    Raises
    ------
    RuntimeError
        No writable short directory is available.
    """
    roots = (pathlib.Path(tempfile.gettempdir()), pathlib.Path.home())
    for root in roots:
        for candidate in (root, *root.parents):
            socket_path = candidate / "cmox-xxxxxxxx" / "ipc.sock"
            if len(os.fsencode(socket_path)) > _MAX_UNIX_SOCKET_PATH_BYTES:
                continue
            if not candidate.is_dir():
                continue
            if not os.access(candidate, os.W_OK | os.X_OK):
                continue
            return candidate
    raise RuntimeError


@pytest.fixture
def short_unix_socket_path() -> cabc.Iterator[Path]:
    """Yield a short Unix socket path and clean up its temporary directory.

    Yields
    ------
    pathlib.Path
        Short socket path kept alive for one test.
    """
    short_root = _short_socket_temp_root() if os.name == "posix" else None
    with tempfile.TemporaryDirectory(prefix="cmox-", dir=short_root) as short_dir:
        yield pathlib.Path(short_dir) / "ipc.sock"


@pytest.fixture
def make_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Callable[..., _CmdMoxManager]:
    """Provide a factory building managers backed by a stub CmdMox.

    Returns
    -------
    cabc.Callable[..., _CmdMoxManager]
        Factory taking a stub request plus stub keyword arguments and
        returning a manager whose CmdMox dependency has been substituted.
    """

    def _make(request: StubRequest, **stub_kwargs: object) -> _CmdMoxManager:
        """Build a manager whose CmdMox is a stub configured by ``stub_kwargs``."""

        def _factory(
            *,
            verify_on_exit: bool = False,
            environment: EnvironmentManager | None = None,
            lifecycle_hint: str | None = None,
            fail_fast: bool = False,
        ) -> StubMox:
            """Build a stub CmdMox that accepts the real constructor keywords."""
            behavior_config = StubMoxBehaviorConfig(
                verify_on_exit=verify_on_exit,
                raise_on_exit=typ.cast("bool", stub_kwargs.get("raise_on_exit", False)),
                raise_on_verify=typ.cast(
                    "bool", stub_kwargs.get("raise_on_verify", False)
                ),
            )
            phase = typ.cast("Phase", stub_kwargs.get("phase", Phase.REPLAY))
            return StubMox(
                phase=phase,
                behavior=behavior_config,
                environment=environment,
                lifecycle_hint=lifecycle_hint,
                fail_fast=fail_fast,
            )

        monkeypatch.setattr(pytest_plugin, "CmdMox", _factory)
        manager = _CmdMoxManager(typ.cast("pytest.FixtureRequest", request))
        assert isinstance(manager.mox, StubMox), (  # ruff: ignore[assert] - the factory must return a stub-backed manager
            "Assertion failed"
        )
        return manager

    return _make
