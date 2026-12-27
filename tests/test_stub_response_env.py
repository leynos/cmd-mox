"""Ensure stub responses do not retain injected environment variables."""

from __future__ import annotations

import pytest

from cmd_mox.controller import CmdMox
from tests.helpers.controller import CommandExecution, execute_command_with_details

pytestmark = [pytest.mark.requires_unix_sockets]


def test_stub_response_env_is_isolated() -> None:
    """Different expectation envs should not leak into static responses."""
    with CmdMox() as mox:
        # Use distinct one-shot stubs to avoid mutating expectations mid-test.
        stub = mox.stub("foo").with_env({"A": "1"}).returns(stdout="ok").times(1)
        mox.replay()

        params = CommandExecution(
            cmd="foo", args="", stdin="", env_var="A", env_val="1"
        )
        result = execute_command_with_details(params)
        assert result.stdout == "ok", "result.stdout should equal 'ok'"
        assert result.returncode == 0, "result.returncode should equal 0"
        assert stub.response.env == {}, "stub.response.env should equal {}"

        stub2 = mox.stub("foo").with_env({"B": "2"}).returns(stdout="ok").times(1)
        params = CommandExecution(
            cmd="foo", args="", stdin="", env_var="B", env_val="2"
        )
        result = execute_command_with_details(params)
        assert result.stdout == "ok", "result.stdout should equal 'ok'"
        assert result.returncode == 0, "result.returncode should equal 0"
        assert stub.response.env == {}, "stub.response.env should equal {}"
        assert stub2.response.env == {}, "stub2.response.env should equal {}"
