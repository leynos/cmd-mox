"""Unit tests for :meth:`cmd_mox.test_doubles.CommandDouble.matches`."""

from __future__ import annotations

from unittest import mock

from hypothesis import given
from hypothesis import strategies as st

from cmd_mox.controller import CmdMox
from cmd_mox.expectations import Expectation
from cmd_mox.ipc import Invocation


def test_matches_delegates_only_for_its_own_command() -> None:
    """matches() accepts its command and rejects others before delegation."""
    double = CmdMox().stub("git").with_args("status")
    matching_invocation = Invocation("git", ["status"], "", {})
    mismatched_invocation = Invocation("hg", ["status"], "", {})

    with mock.patch.object(
        Expectation, "matches", autospec=True, return_value=True
    ) as matches:
        assert double.matches(matching_invocation), (
            "matches() should accept an invocation for its own command"
        )
        matches.assert_called_once_with(double.expectation, matching_invocation)

        matches.reset_mock()

        assert not double.matches(mismatched_invocation), (
            "matches() should reject a different command without delegating"
        )
        matches.assert_not_called()


@given(command_pair=st.tuples(st.text(), st.text()))
def test_matches_rejects_every_different_command_without_delegating(
    command_pair: tuple[str, str],
) -> None:
    """matches() short-circuits arbitrary command-name mismatches."""
    command, different_command = command_pair
    if command == different_command:
        different_command = f"{different_command}\x00"

    double = CmdMox().stub(command)
    invocation = Invocation(different_command, [], "", {})

    with mock.patch.object(
        Expectation, "matches", autospec=True, return_value=True
    ) as matches:
        assert not double.matches(invocation), (
            "matches() should short-circuit a command mismatch without delegating"
        )
        matches.assert_not_called()


_PREDICATE_RESULTS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(),
    st.text(),
    st.binary(),
    st.lists(st.integers()),
    st.dictionaries(st.text(), st.integers()),
)


def _raise_stdin_predicate_error(stdin: str) -> object:
    """Raise to exercise the predicate exception boundary."""
    msg = f"cannot inspect stdin {stdin!r}"
    raise RuntimeError(msg)


@given(result=_PREDICATE_RESULTS)
def test_matches_coerces_stdin_predicate_results_with_bool(result: object) -> None:
    """A stdin predicate's arbitrary result is coerced with ``bool``."""
    double = CmdMox().spy("tool").with_stdin(lambda _stdin: result)
    invocation = Invocation("tool", [], "payload", {})
    assert double.matches(invocation) is bool(result)


def test_matches_treats_stdin_predicate_exceptions_as_non_matches() -> None:
    """A raising stdin predicate is a non-match, not a propagated error."""
    double = CmdMox().spy("tool").with_stdin(_raise_stdin_predicate_error)
    invocation = Invocation("tool", [], "payload", {})
    assert double.matches(invocation) is False
