"""Example tests demonstrating spies."""

from __future__ import annotations

import subprocess
import typing as typ

from examples._utils import resolve_command

pytest_plugins = ("cmd_mox.pytest_plugin",)

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    from cmd_mox.controller import CmdMox


def test_spy_records_invocations_for_assertions(cmd_mox: CmdMox) -> None:
    """Spies record calls for later inspection and assertions."""
    # The fixture's teardown verification enforces this explicit count, so the
    # command below must run exactly once.
    spy = cmd_mox.spy("whoami").returns(stdout="tester").times_called(1)

    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - command path derives from the shim setup
        [resolve_command("whoami")],
        capture_output=True,
        text=True,
        check=True,
        shell=False,
    )

    assert result.stdout == "tester", "result.stdout should equal 'tester'"
    assert spy.call_count == 1, "spy.call_count should equal 1"
    spy.assert_called()
    spy.assert_called_with()
