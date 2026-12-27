"""pytest-bdd steps that manage shim lifecycle and cleanup."""

from __future__ import annotations

import collections.abc as cabc
import os
import typing as typ
from pathlib import Path

from pytest_bdd import parsers, then, when

from cmd_mox.environment import EnvironmentManager

type ReplayInterruptionMapping = cabc.Mapping[str, Path | EnvironmentManager | None]

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    from cmd_mox.controller import CmdMox


def _require_replay_shim_dir(mox: CmdMox) -> Path:
    """Return the shim directory when replay is active, asserting availability.

    Returns
    -------
    Path
        The active shim directory.

    Raises
    ------
    AssertionError
        If replay is not active or the shim directory is unavailable.
    """
    env = mox.environment
    if env is None or env.shim_dir is None:
        msg = "Replay environment is unavailable"
        raise AssertionError(msg)
    return Path(env.shim_dir)


@when(parsers.cfparse('the shim for "{cmd}" is broken'))
def break_shim_symlink(mox: CmdMox, cmd: str) -> None:
    """Simulate a broken shim cross-platform for corruption scenarios."""
    shim_dir = _require_replay_shim_dir(mox)
    if os.name == "nt":
        removed = False
        for ext in (".cmd", ".bat", ".exe"):
            candidate = shim_dir / f"{cmd}{ext}"
            if candidate.exists():
                candidate.unlink()
                removed = True
        assert removed, f"No shim for {cmd!r} found under {shim_dir}"
        for ext in (".cmd", ".bat", ".exe"):
            assert not (shim_dir / f"{cmd}{ext}").exists(), (
                "The shim should be removed during cleanup"
            )
        return

    shim_path = shim_dir / cmd
    missing_target = shim_path.with_name(f"{cmd}-missing-target")
    shim_path.unlink(missing_ok=True)
    shim_path.symlink_to(missing_target)
    assert shim_path.is_symlink(), "Expected shim_path.is_symlink()"
    assert not shim_path.exists(), "Unexpected shim_path.exists()"


@when(parsers.cfparse('I register the command "{cmd}" during replay'))
def register_command_during_replay(mox: CmdMox, cmd: str) -> None:
    """Re-register *cmd* so CmdMox can repair its shim."""
    _require_replay_shim_dir(mox)
    mox.register_command(cmd)


@then("the shim directory should be cleaned up after interruption")
def check_shim_dir_cleaned(
    replay_interruption_state: ReplayInterruptionMapping,
) -> None:
    """Assert the temporary shim directory no longer exists."""
    shim_dir = typ.cast("Path", replay_interruption_state["shim_dir"])
    assert not shim_dir.exists(), "Unexpected shim_dir.exists()"
    assert replay_interruption_state["manager_active"] is None, (
        "replay_interruption_state['manager_active'] should be None"
    )


@then("the IPC socket should be cleaned up after interruption")
def check_socket_cleaned(
    replay_interruption_state: ReplayInterruptionMapping,
) -> None:
    """Assert the IPC socket path no longer exists."""
    socket_path = typ.cast("Path", replay_interruption_state["socket_path"])
    assert not socket_path.exists(), "Unexpected socket_path.exists()"
