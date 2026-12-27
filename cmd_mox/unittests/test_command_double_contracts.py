"""Static and dynamic command responses and spy diagnostics."""

from __future__ import annotations

from unittest import mock

import pytest

from cmd_mox import CmdMox, Invocation, Response


def test_response_defaults_and_overrides() -> None:
    """Static and dynamic responses carry both streams and the status."""
    double = CmdMox().stub("echo")
    assert double.passthrough_mode is False, "Unexpected passthrough"
    assert double.returns().response == Response(), "Changed response defaults"
    expected = Response(stdout="out", stderr="err", exit_code=23)
    assert double.returns("out", "err", 23).response == expected, "Lost response fields"
    double.runs(lambda _: ("out", "err", 23))
    assert double.handler is not None, "Missing handler"
    invocation = Invocation(command="echo", args=[], stdin="", env={})
    assert double.handler(invocation) == expected, "Tuple lost response fields"


def test_invalid_handler_result() -> None:
    """Identify an invalid handler result by value and type."""
    double = CmdMox().stub("echo").runs(mock.Mock(return_value=23))
    assert double.handler is not None, "Missing handler"
    invocation = Invocation(command="echo", args=[], stdin="", env={})
    with pytest.raises(TypeError, match="Handler result") as failure:
        double.handler(invocation)
    assert str(failure.value) == (
        "Handler result must be a tuple of (str, str, int), got <class 'int'>: 23"
    ), "Incomplete handler diagnostic"


def test_spy_diagnostics_keep_command_context() -> None:
    """Git push's upstream option must keep its ordinary remote visible."""
    with pytest.raises(ValueError, match=r"^passthrough\(\) is only valid for spies$"):
        CmdMox().stub("git").passthrough()
    spy = CmdMox().spy("git")
    with pytest.raises(
        AssertionError,
        match=r"^Expected 'git' to be called at least once but it was never called$",
    ):
        spy.assert_called()
    spy.record_invocation(
        Invocation(command="git", args=["push", "-u", "origin"], stdin="", env={})
    )
    with pytest.raises(AssertionError, match="origin"):
        spy.assert_not_called()
    with pytest.raises(AssertionError, match="origin"):
        spy.assert_called_with("push", "-u", "upstream")
