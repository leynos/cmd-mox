"""pytest-bdd steps that configure command doubles and behaviours."""

from __future__ import annotations

import shlex
import typing as typ

import pytest
from pytest_bdd import given, parsers, when

from cmd_mox.comparators import Any, Contains, IsA, Predicate, Regex, StartsWith
from cmd_mox.expectations import Expectation
from cmd_mox.ipc import Response
from tests.helpers.parameters import (
    CommandOutput,
    EnvVar,
    decode_placeholders,
    resolve_empty_placeholder,
)

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    from cmd_mox.controller import CmdMox
    from cmd_mox.ipc import Invocation


@given(parsers.cfparse('the command "{cmd}" is stubbed to return "{text}"'))
def stub_command(mox: CmdMox, cmd: str, text: str) -> None:
    """Configure a stubbed command."""
    mox.stub(cmd).returns(stdout=text)


def _require_env_value(invocation: Invocation, expected: EnvVar) -> str:
    """Return the shim environment value for *expected*, asserting it matches.

    Returns
    -------
    str
        The value recorded on *invocation* for ``expected.name``.

    Raises
    ------
    AssertionError
        If the recorded value differs from ``expected.value``.
    """
    actual = invocation.env.get(expected.name)
    if actual != expected.value:
        msg = (
            "expected shim env "
            f"{expected.name!r} to equal {expected.value!r} but got {actual!r}"
        )
        raise AssertionError(msg)
    return actual


@given(
    parsers.cfparse(
        'the command "{cmd}" is stubbed to return stdout "{stdout}" '
        'stderr "{stderr}" exit code {code:d}'
    )
)
def stub_command_full(
    mox: CmdMox, cmd: str, stdout: str, stderr: str, code: int
) -> None:
    """Configure a stubbed command with explicit streams and exit code."""
    output = CommandOutput(stdout=stdout, stderr=stderr, exit_code=code)
    mox.stub(cmd).returns(
        stdout=output.stdout,
        stderr=output.stderr,
        exit_code=output.exit_code,
    )


@given(parsers.cfparse('the command "{cmd}" is stubbed to run a handler'))
def stub_runs(mox: CmdMox, cmd: str) -> None:
    """Configure a stub with a dynamic handler."""

    def handler(invocation: Invocation) -> tuple[str, str, int]:
        """Assert the invocation targets *cmd* and return a canned success."""
        assert invocation.command == cmd, "invocation.command should equal cmd"
        return ("handled", "", 0)

    mox.stub(cmd).runs(handler)


@given(parsers.cfparse('the command "{cmd}" is mocked to return "{text}"'))
def mock_command(mox: CmdMox, cmd: str, text: str) -> None:
    """Configure a mocked command."""
    mox.mock(cmd).returns(stdout=text)


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked to return "{text}" with comparator args'
    )
)
def mock_with_comparator_args(mox: CmdMox, cmd: str, text: str) -> None:
    """Mock command using various comparators for argument matching."""
    mox.mock(cmd).with_matching_args(
        Any(),
        IsA(int),
        Regex(r"^foo\d+$"),
        Contains("bar"),
        StartsWith("baz"),
        Predicate(str.isupper),
    ).returns(stdout=text)


@given(parsers.cfparse('the matcher list for "{cmd}" disappears during matching'))
def matcher_list_disappears(
    monkeypatch: pytest.MonkeyPatch, mox: CmdMox, cmd: str
) -> None:
    """Simulate matchers being cleared mid-validation."""
    expectation = mox.mocks[cmd].expectation
    original_validate = Expectation._validate_matchers

    def tampered(self: Expectation, args: list[str]) -> bool:
        """Clear the expectation's matchers before delegating to the validator."""
        if self is expectation:
            self.match_args = None
        return original_validate(self, args)

    monkeypatch.setattr(Expectation, "_validate_matchers", tampered)


@given(
    parsers.re(
        r'the command "(?P<cmd>[^"]+)" is mocked to return "(?P<text>[^"]+)" '
        r"times (?P<count>\d+)"
    )
)
def mock_command_times(mox: CmdMox, cmd: str, text: str, count: str) -> None:
    """Configure a mocked command with an expected call count using times()."""
    expectation = mox.mock(cmd).returns(stdout=text)
    expectation.times(int(count))


@given(
    parsers.re(
        r'the command "(?P<cmd>[^"]+)" is mocked to return "(?P<text>[^"]+)" '
        r"times called (?P<count>\d+)"
    )
)
def mock_command_times_called(mox: CmdMox, cmd: str, text: str, count: str) -> None:
    """Configure a mocked command with an expected call count using times_called()."""
    expectation = mox.mock(cmd).returns(stdout=text)
    expectation.times_called(int(count))


@given(parsers.cfparse('the command "{cmd}" is spied to return "{text}"'))
def spy_command(mox: CmdMox, cmd: str, text: str) -> None:
    """Configure a spied command that returns canned stdout."""
    mox.spy(cmd).returns(stdout=text)


@given(
    parsers.cfparse('the command "{cmd}" is spied to return "{text}" times {count:d}')
)
def spy_command_times(mox: CmdMox, cmd: str, text: str, count: int) -> None:
    """Configure a spied command with an explicit count using times()."""
    mox.spy(cmd).returns(stdout=text).times(count)


@given(
    parsers.cfparse(
        'the command "{cmd}" is spied to return "{text}" times called {count:d}'
    )
)
def spy_command_times_called(mox: CmdMox, cmd: str, text: str, count: int) -> None:
    """Configure a spied command with an explicit count using times_called()."""
    mox.spy(cmd).returns(stdout=text).times_called(count)


@when(
    parsers.re(
        r"requesting an invalid count of (?P<count>-?\d+) on the spy "
        r'"(?P<cmd>[^"]+)" using (?P<method>times|times_called) raises ValueError'
    )
)
def invalid_spy_count(mox: CmdMox, count: str, cmd: str, method: str) -> None:
    """Assert an invalid spy count is rejected and leaves the spy permissive."""
    spy = mox.spies[cmd]
    with pytest.raises(ValueError, match=r"^count must be >= 0$"):
        getattr(spy, method)(int(count))
    assert spy.expectation.count_explicit is False, (
        "a rejected count must not mark the spy as explicitly counted"
    )


@given(parsers.cfparse('the command "{cmd}" is spied to passthrough'))
def spy_passthrough(mox: CmdMox, cmd: str) -> None:
    """Configure a command spy that forwards to the real executable."""
    mox.spy(cmd).passthrough()


@given(parsers.cfparse('the command "{cmd}" is spied to passthrough times {count:d}'))
def spy_passthrough_times(mox: CmdMox, cmd: str, count: int) -> None:
    """Configure a passthrough spy with an explicit invocation count."""
    mox.spy(cmd).passthrough().times(count)


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked with args "{args}" returning "{text}" in order'
    )
)
def mock_with_args_in_order(mox: CmdMox, cmd: str, args: str, text: str) -> None:
    """Configure an ordered mock with arguments."""
    decoded = decode_placeholders(args)
    mox.mock(cmd).with_args(*shlex.split(decoded)).returns(stdout=text).in_order()


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked with args "{args}" returning "{text}" any order'
    )
)
def mock_with_args_any_order(mox: CmdMox, cmd: str, args: str, text: str) -> None:
    """Configure an unordered mock with arguments."""
    decoded = decode_placeholders(args)
    mox.mock(cmd).with_args(*shlex.split(decoded)).returns(stdout=text).any_order()


@given(parsers.cfparse('the expectation for "{cmd}" is marked in order'))
def mark_expectation_in_order(mox: CmdMox, cmd: str) -> None:
    """Mark an existing double's expectation ordered through the expectation API."""
    mox.mocks[cmd].expectation.in_order()


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked with args "{args}" returning "{text}"'
    )
)
def mock_with_args_default_order(mox: CmdMox, cmd: str, args: str, text: str) -> None:
    """Configure a mock with arguments using default ordering."""
    decoded = decode_placeholders(args)
    mox.mock(cmd).with_args(*shlex.split(decoded)).returns(stdout=text)


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked with stdin "{stdin}" and args "{args}" '
        'returning "{text}"'
    )
)
def mock_with_args_and_stdin(
    mox: CmdMox, cmd: str, stdin: str, args: str, text: str
) -> None:
    """Configure a mock that expects arguments and stdin."""
    decoded_args = decode_placeholders(args)
    resolved_stdin = resolve_empty_placeholder(stdin)
    mox.mock(cmd).with_args(*shlex.split(decoded_args)).with_stdin(
        resolved_stdin
    ).returns(stdout=text)


@given(parsers.cfparse('the command "{cmd}" is stubbed with env var "{var}"="{val}"'))
def stub_with_env(mox: CmdMox, cmd: str, var: str, val: str) -> None:
    """Stub command that outputs an injected env variable."""

    def handler(invocation: Invocation) -> tuple[str, str, int]:
        """Return the injected environment variable's value as stdout."""
        return (invocation.env.get(var, ""), "", 0)

    mox.stub(cmd).with_env({var: val}).runs(handler)


@given(
    parsers.cfparse(
        'the command "{cmd}" is mocked with env var "{var}"="{val}" returning "{text}"'
    )
)
def mock_with_env_returns(mox: CmdMox, cmd: str, var: str, val: str, text: str) -> None:
    """Mock command returning a canned response with injected environment."""
    env = EnvVar(name=var, value=val)
    mox.mock(cmd).with_env({env.name: env.value}).returns(stdout=text)


@given(parsers.cfparse('the command "{cmd}" seeds shim env var "{var}"="{val}"'))
def stub_seeds_shim_env(mox: CmdMox, cmd: str, var: str, val: str) -> None:
    """Stub command that injects an environment override for future shims."""

    def handler(_: Invocation) -> Response:
        """Return a response that seeds the shim environment variable."""
        return Response(env={var: val})

    mox.stub(cmd).runs(handler)


def _stub_expect_and_seed_env_impl(
    mox: CmdMox,
    cmd: str,
    expected: EnvVar,
    seed: EnvVar,
) -> None:
    """Stub that validates one env var before seeding another."""

    def handler(invocation: Invocation) -> Response:
        """Require the expected env var, then seed the other variable."""
        _require_env_value(invocation, expected)
        return Response(env={seed.name: seed.value})

    mox.stub(cmd).runs(handler)


@given(
    parsers.cfparse(
        'the command "{cmd}" expects shim env var "{expected}"="{value}" '
        'and seeds "{var}"="{val}"'
    )
)
def stub_expect_and_seed_env(
    mox: CmdMox, cmd: str, expected: str, value: str, var: str, val: str
) -> None:
    """Stub that validates an inherited env var before injecting another."""
    expected_env = EnvVar(name=expected, value=value)
    seed_env = EnvVar(name=var, value=val)
    _stub_expect_and_seed_env_impl(mox, cmd, expected_env, seed_env)


def _stub_records_merged_env_impl(
    mox: CmdMox,
    cmd: str,
    first: EnvVar,
    second: EnvVar,
) -> None:
    """Stub that asserts merged shim environment values."""

    def handler(invocation: Invocation) -> tuple[str, str, int]:
        """Return both merged env values joined by a plus sign."""
        actual_first = _require_env_value(invocation, first)
        actual_second = _require_env_value(invocation, second)
        return (f"{actual_first}+{actual_second}", "", 0)

    mox.stub(cmd).runs(handler)


@given(
    parsers.cfparse(
        'the command "{cmd}" records shim env vars "{first}"="{first_val}" '
        'and "{second}"="{second_val}"'
    )
)
def stub_records_merged_env(
    mox: CmdMox, cmd: str, first: str, first_val: str, second: str, second_val: str
) -> None:
    """Stub that asserts merged shim environment values."""
    first_env = EnvVar(name=first, value=first_val)
    second_env = EnvVar(name=second, value=second_val)
    _stub_records_merged_env_impl(mox, cmd, first_env, second_env)


@given(parsers.cfparse('the command "{cmd}" requires env var "{var}"="{val}"'))
def command_requires_env(mox: CmdMox, cmd: str, var: str, val: str) -> None:
    """Attach an environment requirement to an existing double.

    Raises
    ------
    AssertionError
        If *cmd* has not been registered as a mock, stub, or spy.
    """
    for collection in (mox.mocks, mox.stubs, mox.spies):
        double = collection.get(cmd)
        if double is not None:
            double.expectation.with_env({var: val})
            return

    msg = f"Command {cmd!r} has not been registered"
    raise AssertionError(msg)
