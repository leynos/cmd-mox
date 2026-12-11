"""Lifecycle and PATH tests for :class:`EnvironmentManager`."""

from __future__ import annotations

import os
import tempfile
import typing as typ

import pytest

import cmd_mox.environment as envmod
from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    EnvironmentManager,
)
from cmd_mox.unittests._env_helpers import require_shim_dir

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_new_manager_starts_inactive_with_default_prefix() -> None:
    """A fresh manager owns no paths, timeout, or environment snapshot."""
    manager = EnvironmentManager()

    assert manager.shim_dir is None
    assert manager.socket_path is None
    assert manager.ipc_timeout is None
    assert manager._created_dir is None
    assert manager._orig_env is None
    assert manager._prefix == "cmdmox-"
    assert manager.original_environment == {}
    assert EnvironmentManager.get_active_manager() is None


def test_custom_prefix_names_the_temporary_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The constructor prefix is the one the temporary directory uses."""
    # A shortened 8.3 alias does not retain the prefix, so this test keeps the
    # real temporary name by raising the shortening threshold out of reach.
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)

    with EnvironmentManager(prefix="custom-prefix-") as env:
        assert env._prefix == "custom-prefix-"
        assert env.shim_dir is not None
        assert env.shim_dir.name.startswith("custom-prefix-")


def test_enter_returns_self_and_records_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry yields the manager itself and snapshots the live environment."""
    monkeypatch.setenv("CMOX_SNAPSHOT_SENTINEL", "before")
    manager = EnvironmentManager()

    with manager as entered:
        assert entered is manager
        assert EnvironmentManager.get_active_manager() is manager
        assert manager.original_environment["CMOX_SNAPSHOT_SENTINEL"] == "before"
        assert manager._created_dir == manager.shim_dir
        assert manager.shim_dir is not None
        assert manager.shim_dir.exists()

    assert EnvironmentManager.get_active_manager() is None
    assert manager._orig_env is None
    assert os.environ["CMOX_SNAPSHOT_SENTINEL"] == "before"


def test_enter_rejects_reentry_of_the_same_instance() -> None:
    """Re-entering an active manager reports the nesting prohibition."""
    with (
        EnvironmentManager() as manager,
        pytest.raises(RuntimeError, match=r"^EnvironmentManager cannot be nested$"),
    ):
        manager.__enter__()


def test_enter_rejects_a_second_manager_in_the_same_thread() -> None:
    """A second manager cannot activate while another is active."""
    other = EnvironmentManager()

    with EnvironmentManager():
        with pytest.raises(
            RuntimeError, match=r"^EnvironmentManager cannot be nested$"
        ):
            other.__enter__()
        assert other._orig_env is None
        assert other.shim_dir is None
        assert other.socket_path is None


def test_enter_prepends_the_shim_directory_to_existing_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim directory is the first PATH entry, followed by the original."""
    original_path = os.pathsep.join(["/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", original_path)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        assert os.environ["PATH"] == os.pathsep.join([
            str(env.shim_dir),
            original_path,
        ])


def test_enter_builds_path_without_an_original_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent PATH becomes the shim directory plus a trailing separator."""
    monkeypatch.delenv("PATH", raising=False)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        assert os.environ["PATH"] == str(env.shim_dir) + os.pathsep

    assert "PATH" not in os.environ


def test_enter_exports_socket_and_clears_stale_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry exports the socket and removes an inherited timeout variable."""
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, "9.0")
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, "stale")

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        expected_socket = env.shim_dir / "ipc.sock"
        assert env.socket_path == expected_socket
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(expected_socket)
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ

    assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "9.0"
    assert os.environ[CMOX_IPC_SOCKET_ENV] == "stale"


def test_enter_sets_and_restores_pathext_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A simulated Windows entry adds ``.CMD`` and restores the snapshot."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    monkeypatch.setenv("PATHEXT", ".COM")
    expected = os.pathsep.join([".COM", ".CMD"])

    with EnvironmentManager():
        assert os.environ["PATHEXT"] == expected

    assert os.environ["PATHEXT"] == ".COM"


def test_enter_defaults_pathext_on_windows_and_restores_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``PATHEXT`` receives the default list, then disappears."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    monkeypatch.delenv("PATHEXT", raising=False)
    expected = os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"])

    with EnvironmentManager():
        assert os.environ["PATHEXT"] == expected

    assert "PATHEXT" not in os.environ


def test_enter_uses_and_removes_a_shortened_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The manager adopts the shortened alias and removes it on exit."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    temporary = tmp_path / "unshortened"
    temporary.mkdir()
    short_alias = tmp_path / "SHORT~1"
    short_alias.mkdir()

    def fake_mkdtemp(*, prefix: str) -> str:
        """Return the unshortened directory the manager asked for."""
        assert prefix == "cmdmox-"
        return str(temporary)

    monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(envmod, "_get_short_path", lambda _path: short_alias)

    with EnvironmentManager() as env:
        assert env.shim_dir == short_alias
        assert env._created_dir == short_alias

    assert not short_alias.exists()
    temporary.rmdir()


def test_manager_can_be_reused_after_exit() -> None:
    """An exited manager is inactive and may enter again."""
    manager = EnvironmentManager()

    with manager as first:
        first_dir = require_shim_dir(first)

    with manager as second:
        second_dir = require_shim_dir(second)
        assert second is manager
        assert second_dir != first_dir
        assert second_dir.exists()

    assert not second_dir.exists()
    assert EnvironmentManager.get_active_manager() is None
