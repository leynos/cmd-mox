"""Execute the public class docstring examples as behavioural tests.

The examples published on ``CmdMox``, ``CommandDouble``, and ``Expectation``
are part of the documented contract, so each one has a test that performs the
same steps and checks the same outcome.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from cmd_mox import CmdMox, Expectation, Invocation

pytestmark = pytest.mark.requires_unix_sockets


def test_cmdmox_class_example_verifies_a_mocked_call() -> None:
    """The CmdMox example mocks git, replays, runs it, and verifies."""
    with CmdMox() as mox:
        mox.mock("git").with_args("status").returns(stdout="clean\n")
        mox.replay()
        git = shutil.which("git")
        assert git is not None, "git did not resolve to the replay shim"
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - the test executes the shim prepared by CmdMox
            [git, "status"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=True,
        )
        mox.verify()

    assert result.stdout == "clean\n"


def test_command_double_class_example_configures_and_inspects() -> None:
    """The CommandDouble example configures a stub and checks a spy."""
    mox = CmdMox()
    date = mox.stub("date").with_args("+%F").returns(stdout="2026-11-18\n")
    assert date.expectation.args == ["+%F"]

    ping = mox.spy("ping")
    ping.assert_not_called()


def test_expectation_class_example_matches_stdin() -> None:
    """The Expectation example matches literal and predicate stdin."""
    invocation = Invocation("sort", [], "pear\napple\n", {})

    assert Expectation("sort").with_stdin("pear\napple\n").matches(invocation)
    assert (
        Expectation("sort").with_stdin(lambda text: "apple" in text).matches(invocation)
    )
