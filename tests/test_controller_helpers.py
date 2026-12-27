"""Unit tests for controller helper functions."""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.controller import CmdMox

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    from cmd_mox.ipc import Invocation

from tests.helpers.controller import (
    CommandExecution,
    JournalEntryExpectation,
    _find_matching_journal_entry,
    execute_command_with_details,
    verify_journal_entry_details,
)

pytestmark = [pytest.mark.requires_unix_sockets]


def test_execute_and_verify_helpers() -> None:
    """Ensure helper functions execute and verify invocations."""

    def handler(inv: Invocation) -> tuple[str, str, int]:
        """Assert the arguments, stdin and environment, then return a canned reply."""
        assert inv.args == ["--flag"], "Assertion failed"
        assert inv.stdin == "stdin", "Assertion failed"
        assert inv.env.get("ENV_VAR") == "VALUE", "Assertion failed"
        return ("handled", "", 0)

    with CmdMox() as mox:
        mox.stub("foo").runs(handler)
        mox.replay()
        params = CommandExecution(
            cmd="foo",
            args="--flag",
            stdin="stdin",
            env_var="ENV_VAR",
            env_val="VALUE",
        )
        result = execute_command_with_details(params)
    # Sanity-check handler result
    assert result.stdout.strip() == "handled", "Assertion failed"
    assert result.returncode == 0, "Assertion failed"
    expectation = JournalEntryExpectation(
        cmd="foo",
        args="--flag",
        stdin="stdin",
        env_var="ENV_VAR",
        env_val="VALUE",
        stdout="handled",
        stderr="",
        exit_code=0,
    )
    verify_journal_entry_details(mox, expectation)


def test_find_matching_journal_entry_returns_most_recent() -> None:
    """Prefer the most recent journal entry when multiple match."""

    def handler(inv: Invocation) -> tuple[str, str, int]:
        """Echo the invocation's stdin back as stdout."""
        return (inv.stdin, "", 0)

    with CmdMox() as mox:
        mox.stub("foo").runs(handler)
        mox.replay()
        params = CommandExecution(
            cmd="foo",
            args="--flag",
            stdin="first",
            env_var="ENV",
            env_val="VAL",
        )
        execute_command_with_details(params)
        params = CommandExecution(
            cmd="foo",
            args="--flag",
            stdin="second",
            env_var="ENV",
            env_val="VAL",
        )
        execute_command_with_details(params)
        expectation = JournalEntryExpectation(cmd="foo", args="--flag")
        inv = _find_matching_journal_entry(mox, expectation)
    assert inv.stdin == "second", "Assertion failed"


def test_helpers_raise_on_mismatch() -> None:
    """Helpers raise when expectations are not met."""

    def handler(inv: Invocation) -> tuple[str, str, int]:
        """Return a successful reply that mismatches the expected exit code."""
        return ("out", "", 0)

    with CmdMox() as mox:
        mox.stub("foo").runs(handler)
        mox.replay()
        params = CommandExecution(
            cmd="foo",
            args="",
            stdin="",
            env_var="ENV",
            env_val="VAL",
        )
        execute_command_with_details(params)
        expectation = JournalEntryExpectation(cmd="foo", exit_code=1)
        with pytest.raises(AssertionError, match="exit_code"):
            verify_journal_entry_details(mox, expectation)
    with pytest.raises(AssertionError, match="does not contain expected entry"):
        _find_matching_journal_entry(mox, JournalEntryExpectation(cmd="bar"))


def test_bdd_launch_bounds_wait_and_supplies_eof() -> None:
    """A command without input must never block on inherited stdin."""
    import subprocess
    from unittest import mock

    from tests.helpers.controller import RUN_TIMEOUT_SECONDS
    from tests.steps.command_execution import run_command

    with mock.patch.object(subprocess, "run") as launch:
        run_command(CmdMox(), "probe")
    options = launch.call_args.kwargs
    assert options.get("timeout") == RUN_TIMEOUT_SECONDS, "missing child deadline"
    assert options.get("stdin") == subprocess.DEVNULL, "inherited stdin can block"
