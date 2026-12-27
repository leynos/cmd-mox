"""IPC timeout export tests for :class:`EnvironmentManager`."""

from __future__ import annotations

import math
import os

import pytest

from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    EnvironmentManager,
)


def test_export_removes_an_inherited_timeout_when_none_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exporting with no stored override leaves the timeout variable absent."""
    monkeypatch.delenv(CMOX_IPC_TIMEOUT_ENV, raising=False)

    with EnvironmentManager() as env:
        env.export_ipc_environment()
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ, (
            "an unset timeout must not be exported"
        )
        assert env.ipc_timeout is None, "the stored timeout must stay unset"


def test_export_replaces_a_stored_override() -> None:
    """A second explicit export replaces both the value and the variable."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=2.5)
        env.export_ipc_environment(timeout=4.0)

        assert env.ipc_timeout is not None, "the timeout must be stored"
        assert math.isclose(env.ipc_timeout, 4.0), "the latest timeout must win"
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "4.0", (
            "the latest timeout must be exported"
        )


def test_export_renders_an_integer_timeout_as_text() -> None:
    """Integer overrides are stored and exported in their shortest form."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=3)

        assert env.ipc_timeout == 3, "an integer timeout must be stored as given"
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "3", (
            "an integer timeout must be exported without a decimal point"
        )


def test_invalid_override_leaves_the_stored_timeout_unchanged() -> None:
    """A rejected override does not disturb a previously valid one."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=2.5)

        with pytest.raises(ValueError, match=r"^timeout must be > 0 and finite$"):
            env.export_ipc_environment(timeout=0)

        assert env.ipc_timeout is not None, "the stored timeout must survive"
        assert math.isclose(env.ipc_timeout, 2.5), (
            "a rejected override must not replace the stored timeout"
        )
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "2.5", (
            "a rejected override must not change the exported timeout"
        )
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(env.socket_path), (
            "a rejected override must not disturb the socket export"
        )


@pytest.mark.parametrize("invalid", [None, True])
def test_export_rejects_non_numeric_overrides_exactly(
    invalid: object,
) -> None:
    """``None`` and booleans are rejected with the real-number message."""
    with (
        EnvironmentManager() as env,
        pytest.raises(TypeError, match=r"^timeout must be a real number$"),
    ):
        env.export_ipc_environment(timeout=invalid)  # ty: ignore[invalid-argument-type] - exercise invalid runtime input


def test_export_rejects_negative_infinity_exactly() -> None:
    """Negative infinity is numeric but fails the positive-finite bound."""
    with (
        EnvironmentManager() as env,
        pytest.raises(ValueError, match=r"^timeout must be > 0 and finite$"),
    ):
        env.export_ipc_environment(timeout=float("-inf"))
