"""Tests for parsing the shim's launch configuration."""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    CMOX_REAL_COMMAND_ENV_PREFIX,
    CMOX_SHIM_COMMAND_ENV,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_shim_config_uses_one_environment_snapshot(tmp_path: Path) -> None:
    """A single parse binds command identity, endpoint and override together."""
    from cmd_mox._shim_config import ShimConfig

    socket_path = tmp_path / "ipc.sock"
    environ = {
        CMOX_IPC_SOCKET_ENV: str(socket_path),
        CMOX_IPC_TIMEOUT_ENV: "2.5",
        CMOX_SHIM_COMMAND_ENV: "tool",
        f"{CMOX_REAL_COMMAND_ENV_PREFIX}tool": "/usr/bin/tool",
    }

    config = ShimConfig.from_environ(environ, executable="fallback")
    environ[CMOX_IPC_SOCKET_ENV] = "/changed"

    assert config.socket_path == socket_path, "config lost its original endpoint"
    assert config.timeout == pytest.approx(2.5), "config lost its timeout"
    assert config.command_name == "tool", "config lost the command alias"
    assert config.real_command_override == "/usr/bin/tool", (
        "config lost the real-command override"
    )
    assert config.deadline_from(100.0) == pytest.approx(102.5), (
        "config did not anchor one shared deadline"
    )


@pytest.mark.parametrize("raw", ["nan", "inf", "-1", "0", "bad"])
def test_shim_config_rejects_invalid_timeout(raw: str) -> None:
    """Every nonpositive, nonfinite and nonnumeric timeout is rejected."""
    from cmd_mox._shim_config import ShimConfig, ShimConfigError

    with pytest.raises(ShimConfigError, match="invalid CMOX_IPC_TIMEOUT"):
        ShimConfig.from_environ(
            {CMOX_IPC_SOCKET_ENV: "/run/cmd-mox.sock", CMOX_IPC_TIMEOUT_ENV: raw},
            executable="tool",
        )


def test_shim_config_rejects_missing_socket() -> None:
    """A missing endpoint fails before stdin capture or any IPC attempt."""
    from cmd_mox._shim_config import ShimConfig, ShimConfigError

    with pytest.raises(ShimConfigError, match="socket not specified"):
        ShimConfig.from_environ({}, executable="tool")


def test_shim_config_defaults_to_launcher_name_and_timeout() -> None:
    """The launcher name and five-second budget apply without overrides."""
    from cmd_mox._shim_config import ShimConfig

    config = ShimConfig.from_environ(
        {CMOX_IPC_SOCKET_ENV: "/run/cmd-mox.sock"},
        executable="/shims/git",
    )

    assert config.command_name == "git", "config lost the launcher name"
    assert config.timeout == pytest.approx(5.0), "config lost the default budget"
    assert config.real_command_override is None, "config invented an override"
