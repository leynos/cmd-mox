"""Execute the public class docstring examples as behavioural tests.

The examples published on ``CmdMox``, ``CommandDouble``, and ``Expectation``
are part of the documented contract, so each one has a test that performs the
same steps and checks the same outcome.
"""

from __future__ import annotations

import doctest
import shutil
import subprocess

import pytest

import cmd_mox.controller
import cmd_mox.expectations
import cmd_mox.test_doubles
from cmd_mox import CmdMox, Expectation, Invocation

pytestmark = pytest.mark.requires_unix_sockets


def test_cmdmox_class_example_verifies_a_mocked_call() -> None:
    """The CmdMox example mocks git, replays, runs it, and verifies."""
    with CmdMox() as mox:
        _ = mox.mock("git").with_args("status").returns(stdout="clean\n")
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


_CLASS_EXAMPLES = [
    pytest.param(cmd_mox.controller, cmd_mox.controller.CmdMox, id="CmdMox"),
    pytest.param(
        cmd_mox.test_doubles, cmd_mox.test_doubles.CommandDouble, id="CommandDouble"
    ),
    pytest.param(
        cmd_mox.expectations, cmd_mox.expectations.Expectation, id="Expectation"
    ),
]


def _class_doctest_results(module: object, owner: type) -> tuple[int, int]:
    """Return attempted and failed doctests for *owner*'s docstring."""
    finder = doctest.DocTestFinder()
    runner = doctest.DocTestRunner(verbose=False)
    attempted = 0
    failed = 0
    for test in finder.find(owner, name=owner.__qualname__, globs=dict(vars(module))):
        result = runner.run(test)
        attempted += result.attempted
        failed += result.failed
    return attempted, failed


@pytest.mark.parametrize(("module", "owner"), _CLASS_EXAMPLES)
def test_class_docstring_examples_execute_as_doctests(
    module: object, owner: type
) -> None:
    """Each public class example runs and attempts at least one case."""
    attempted, failed = _class_doctest_results(module, owner)
    assert attempted > 0, f"{owner.__qualname__} has no executable doctest"
    assert failed == 0, f"{owner.__qualname__}: {failed} doctest(s) failed"
