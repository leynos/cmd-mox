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

    assert manager.shim_dir is None, "a fresh manager has no shim directory"
    assert manager.socket_path is None, "a fresh manager has no socket path"
    assert manager.ipc_timeout is None, "a fresh manager has no timeout"
    assert manager._created_dir is None, "a fresh manager created no directory"
    assert manager._orig_env is None, "a fresh manager captured no environment"
    assert manager._prefix == "cmdmox-", "the default prefix must be used"
    assert manager.original_environment == {}, "no snapshot is exposed before entry"
    assert EnvironmentManager.get_active_manager() is None, (
        "no manager is active before entry"
    )


def test_custom_prefix_names_the_temporary_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The constructor prefix is the one the temporary directory uses."""
    # A shortened 8.3 alias does not retain the prefix, so this test keeps the
    # real temporary name by raising the shortening threshold out of reach.
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)

    with EnvironmentManager(prefix="custom-prefix-") as env:
        assert env._prefix == "custom-prefix-", "the constructor prefix must win"
        assert env.shim_dir is not None, "entry must create a shim directory"
        assert env.shim_dir.name.startswith("custom-prefix-"), (
            "the temporary directory must use the prefix"
        )


def test_enter_returns_self_and_records_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry yields the manager itself and snapshots the live environment."""
    monkeypatch.setenv("CMOX_SNAPSHOT_SENTINEL", "before")
    manager = EnvironmentManager()

    with manager as entered:
        assert entered is manager, "entry must yield the manager itself"
        assert EnvironmentManager.get_active_manager() is manager, (
            "entry must record the active manager"
        )
        assert manager.original_environment["CMOX_SNAPSHOT_SENTINEL"] == "before", (
            "entry must snapshot the live environment"
        )
        assert manager._created_dir == manager.shim_dir, (
            "the created directory must match the shim directory"
        )
        assert manager.shim_dir is not None, "entry must set the shim directory"
        assert manager.shim_dir.exists(), "entry must create the shim directory"

    assert EnvironmentManager.get_active_manager() is None, (
        "exit must clear the active manager"
    )
    assert manager._orig_env is None, "exit must clear the snapshot"
    assert os.environ["CMOX_SNAPSHOT_SENTINEL"] == "before", (
        "exit must restore unrelated variables"
    )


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
        assert other._orig_env is None, "a rejected manager captures no snapshot"
        assert other.shim_dir is None, "a rejected manager creates no directory"
        assert other.socket_path is None, "a rejected manager sets no socket"


def test_enter_prepends_the_shim_directory_to_existing_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim directory is the first PATH entry, followed by the original."""
    original_path = os.pathsep.join(["/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", original_path)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None, "entry must set the shim directory"
        assert os.environ["PATH"] == os.pathsep.join([
            str(env.shim_dir),
            original_path,
        ]), "the shim directory must lead the original PATH"


def test_enter_builds_path_without_an_original_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent PATH becomes the shim directory plus a trailing separator."""
    monkeypatch.delenv("PATH", raising=False)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None, "entry must set the shim directory"
        assert os.environ["PATH"] == str(env.shim_dir) + os.pathsep, (
            "an absent PATH must become the shim directory and separator"
        )

    assert "PATH" not in os.environ, "exit must restore the absent PATH"


def test_enter_exports_socket_and_clears_stale_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry exports the socket and removes an inherited timeout variable."""
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, "9.0")
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, "stale")

    with EnvironmentManager() as env:
        assert env.shim_dir is not None, "entry must set the shim directory"
        expected_socket = env.shim_dir / "ipc.sock"
        assert env.socket_path == expected_socket, (
            "the socket must live in the shim directory"
        )
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(expected_socket), (
            "entry must export the socket path"
        )
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ, (
            "entry must remove an inherited timeout"
        )

    assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "9.0", (
        "exit must restore the inherited timeout"
    )
    assert os.environ[CMOX_IPC_SOCKET_ENV] == "stale", (
        "exit must restore the inherited socket"
    )


@pytest.mark.parametrize(
    ("initial", "expected_in_context", "expected_after"),
    [
        pytest.param(
            ".COM",
            os.pathsep.join([".COM", ".CMD"]),
            ".COM",
            id="existing",
        ),
        pytest.param(
            None,
            os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"]),
            None,
            id="absent",
        ),
    ],
)
def test_enter_adds_and_restores_pathext_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    initial: str | None,
    expected_in_context: str,
    expected_after: str | None,
) -> None:
    """A simulated Windows entry adds ``.CMD`` then restores the snapshot."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    if initial is None:
        monkeypatch.delenv("PATHEXT", raising=False)
    else:
        monkeypatch.setenv("PATHEXT", initial)

    with EnvironmentManager():
        assert os.environ["PATHEXT"] == expected_in_context, (
            "entry must add .CMD to the snapshot value"
        )

    assert os.environ.get("PATHEXT") == expected_after, (
        "exit must restore the snapshot value"
    )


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
        assert prefix == "cmdmox-", "the default prefix must reach mkdtemp"
        return str(temporary)

    monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(envmod, "_get_short_path", lambda _path: short_alias)

    with EnvironmentManager() as env:
        assert env.shim_dir == short_alias, "entry must adopt the short alias"
        assert env._created_dir == short_alias, (
            "the created directory must be the short alias"
        )

    assert not short_alias.exists(), "exit must remove the short alias"
    temporary.rmdir()


def test_manager_can_be_reused_after_exit() -> None:
    """An exited manager is inactive and may enter again."""
    manager = EnvironmentManager()

    with manager as first:
        first_dir = require_shim_dir(first)

    with manager as second:
        second_dir = require_shim_dir(second)
        assert second is manager, "re-entry must yield the same manager"
        assert second_dir != first_dir, "re-entry must create a new directory"
        assert second_dir.exists(), "re-entry must create its directory"

    assert not second_dir.exists(), "exit must remove the second directory"
    assert EnvironmentManager.get_active_manager() is None, (
        "exit must clear the active manager"
    )
