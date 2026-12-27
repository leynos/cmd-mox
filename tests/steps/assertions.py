"""pytest-bdd assertions that validate controller outcomes."""

from __future__ import annotations

import shlex
import typing as typ

import pytest
from pytest_bdd import parsers, then, when

from tests.helpers.parameters import decode_placeholders
from tests.steps.shim_management import _require_replay_shim_dir

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    import collections.abc as cabc
    import subprocess

    from cmd_mox.controller import CmdMox
    from cmd_mox.errors import VerificationError
    from cmd_mox.test_doubles import CommandDouble


def _require_double(
    doubles: cabc.Mapping[str, CommandDouble], cmd: str, kind: str
) -> CommandDouble:
    """Return the required command double, failing clearly when absent."""
    assert cmd in doubles, f"{kind} for command '{cmd}' not found"
    return doubles[cmd]


def _require_spy(mox: CmdMox, cmd: str) -> CommandDouble:
    """Return the registered spy for *cmd*, failing clearly when absent."""
    return _require_double(mox.spies, cmd, "Spy")


def _require_mock(mox: CmdMox, cmd: str) -> CommandDouble:
    """Return the registered mock for *cmd*, failing clearly when absent."""
    return _require_double(mox.mocks, cmd, "Mock")


@then(parsers.cfparse('the shim for "{cmd}" should end with "{suffix}"'))
def check_shim_suffix(mox: CmdMox, cmd: str, suffix: str) -> None:
    """Ensure the generated shim filename ends with *suffix*."""
    shim_dir = _require_replay_shim_dir(mox)
    matches = sorted(shim_dir.glob(f"{cmd}*"))
    assert matches, f"no shim generated for {cmd}"
    assert matches[0].name.endswith(suffix), (
        f"shim {matches[0].name} does not end with {suffix}"
    )


@then(parsers.cfparse('the output should be "{text}"'))
def check_output(result: subprocess.CompletedProcess[str], text: str) -> None:
    """Ensure the command output matches."""
    assert result.stdout.strip() == text, "result.stdout.strip() should equal text"


@then("the output should be empty")
def check_output_empty(result: subprocess.CompletedProcess[str]) -> None:
    """Ensure the command produced no standard output."""
    assert not result.stdout, "Unexpected result.stdout"


@then(parsers.cfparse("the exit code should be {code:d}"))
def check_exit_code(result: subprocess.CompletedProcess[str], code: int) -> None:
    """Assert the process exit code equals *code*."""
    assert result.returncode == code, "result.returncode should equal code"


@then(parsers.cfparse('the stderr should contain "{text}"'))
def check_stderr(result: subprocess.CompletedProcess[str], text: str) -> None:
    """Ensure standard error output contains *text*."""
    assert text in result.stderr, "text should be in result.stderr"


@then(parsers.cfparse('the stderr should not contain "{text}"'))
def check_stderr_excludes(result: subprocess.CompletedProcess[str], text: str) -> None:
    """Ensure standard error output omits *text*."""
    assert text not in result.stderr, "text should be absent from result.stderr"


@then(parsers.cfparse('the verification error message should contain "{text}"'))
def verification_error_contains(
    verification_error: VerificationError, text: str
) -> None:
    """Assert the captured verification error contains *text*."""
    assert text in str(verification_error), "text should be in str(verification_error)"


@then(parsers.cfparse('the replay error message should contain "{text}"'))
def replay_error_contains(replay_error: Exception, text: str) -> None:
    """Assert the captured replay error contains *text*."""
    assert text in str(replay_error), "text should be in str(replay_error)"


@then(parsers.cfparse('the verification error message should not contain "{text}"'))
def verification_error_excludes(
    verification_error: VerificationError, text: str
) -> None:
    """Assert the captured verification error omits *text*."""
    assert text not in str(verification_error), (
        "text should be absent from str(verification_error)"
    )


@then(parsers.cfparse('the spy "{cmd}" should record {count:d} invocation'))
def check_spy(mox: CmdMox, cmd: str, count: int) -> None:
    """Verify the spy recorded the invocation."""
    spy = _require_spy(mox, cmd)
    assert len(spy.invocations) == count, "len(spy.invocations) should equal count"


@then(parsers.cfparse('the spy "{cmd}" call count should be {count:d}'))
def check_spy_call_count(mox: CmdMox, cmd: str, count: int) -> None:
    """Assert the spy's ``call_count`` equals *count*."""
    spy = _require_spy(mox, cmd)
    assert spy.call_count == count, "spy.call_count should equal count"


@then(parsers.cfparse('the spy "{cmd}" should have been called'))
def spy_assert_called(mox: CmdMox, cmd: str) -> None:
    """Assert the spy was invoked at least once."""
    _require_spy(mox, cmd).assert_called()


@then(
    parsers.cfparse('the spy "{cmd}" should have been called with arguments "{args}"')
)
def spy_assert_called_with(mox: CmdMox, cmd: str, args: str) -> None:
    """Assert the spy's last call used the given arguments."""
    decoded = decode_placeholders(args)
    _require_spy(mox, cmd).assert_called_with(*shlex.split(decoded))


@then(parsers.cfparse('the spy "{cmd}" should not have been called'))
def spy_assert_not_called(mox: CmdMox, cmd: str) -> None:
    """Assert the spy was never invoked."""
    _require_spy(mox, cmd).assert_not_called()


@then(parsers.cfparse('the mock "{cmd}" should record {count:d} invocation'))
def check_mock(mox: CmdMox, cmd: str, count: int) -> None:
    """Verify the mock recorded the invocation."""
    mock = _require_mock(mox, cmd)
    assert len(mock.invocations) == count, "len(mock.invocations) should equal count"


@when(
    parsers.cfparse('I call assert_called on the mock "{cmd}" expecting a TypeError'),
    target_fixture="spy_assertion_error",
)
def call_mock_assert_called_expecting_type_error(mox: CmdMox, cmd: str) -> TypeError:
    """Call a spy assertion on a mock and capture the usage error."""
    mock = _require_mock(mox, cmd)
    with pytest.raises(TypeError) as exc:
        mock.assert_called()
    return exc.value


@then(parsers.cfparse('the spy assertion error message should contain "{text}"'))
def spy_assertion_error_contains(spy_assertion_error: TypeError, text: str) -> None:
    """Assert the captured spy-assertion usage error contains *text*."""
    assert text in str(spy_assertion_error), (
        "text should be in str(spy_assertion_error)"
    )
