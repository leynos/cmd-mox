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
        assert inv.args == ["--flag"], "inv.args should equal ['--flag']"
        assert inv.stdin == "stdin", "inv.stdin should equal 'stdin'"
        assert inv.env.get("ENV_VAR") == "VALUE", (
            "inv.env.get('ENV_VAR') should equal 'VALUE'"
        )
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
    assert result.stdout.strip() == "handled", (
        "result.stdout.strip() should equal 'handled'"
    )
    assert result.returncode == 0, "result.returncode should equal 0"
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
    assert inv.stdin == "second", "inv.stdin should equal 'second'"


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
