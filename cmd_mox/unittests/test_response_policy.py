"""Direct tests for response strategy and expectation environment policy."""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.controller import CmdMox
from cmd_mox.domain import Invocation
from cmd_mox.errors import UnexpectedCommandError
from cmd_mox.response_policy import (
    ResponseStrategy,
    apply_expectation_env,
    select_response_strategy,
)
from tests.helpers.fixtures import write_minimal_replay_fixture

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cmd_mox.test_doubles import CommandDouble


@pytest.fixture
def configured_double() -> CommandDouble:
    """Build a double with overlapping and new expectation values.

    Returns
    -------
    CommandDouble
        A stub whose expected environment has two entries.
    """
    return CmdMox().stub("git").with_env({"EXISTING": "same", "ADDED": "new"})


def test_select_missing_double() -> None:
    """An absent double selects the missing-double strategy."""
    assert select_response_strategy(None) is ResponseStrategy.MISSING_DOUBLE, (
        "An absent double selected the wrong strategy"
    )


def test_select_passthrough_double() -> None:
    """A passthrough spy selects the passthrough strategy."""
    double = CmdMox().spy("git").passthrough()

    assert select_response_strategy(double) is ResponseStrategy.PASSTHROUGH, (
        "A passthrough spy selected the wrong strategy"
    )


def test_select_replay_before_configured_handler(tmp_path: Path) -> None:
    """A replay-backed spy selects fixtures before its normal handler."""
    fixture = write_minimal_replay_fixture(tmp_path)
    double = CmdMox().spy("git").runs(lambda _inv: ("fallback", "", 0)).replay(fixture)

    assert select_response_strategy(double) is ResponseStrategy.REPLAY, (
        "A replay-backed spy selected the wrong strategy"
    )


def test_select_regular_double(configured_double: CommandDouble) -> None:
    """An ordinary double selects the regular strategy."""
    assert select_response_strategy(configured_double) is ResponseStrategy.REGULAR, (
        "An ordinary double selected the wrong strategy"
    )


def test_expectation_environment_merges_and_returns_a_copy(
    configured_double: CommandDouble,
) -> None:
    """Matching values merge without discarding unrelated invocation values."""
    invocation = Invocation(
        command="git", args=[], stdin="", env={"EXISTING": "same", "OTHER": "kept"}
    )

    overrides = apply_expectation_env(configured_double, invocation)

    expected_env = {"EXISTING": "same", "OTHER": "kept", "ADDED": "new"}
    assert invocation.env == expected_env, "Invocation environment was not merged"
    assert overrides == {"EXISTING": "same", "ADDED": "new"}, (
        "Returned overrides did not match the expectation"
    )
    overrides["ADDED"] = "changed"
    assert configured_double.expectation.env["ADDED"] == "new", (
        "Returned overrides shared the expectation mapping"
    )


def test_expectation_environment_conflict_preserves_invocation(
    configured_double: CommandDouble,
) -> None:
    """A conflict reports the existing value before applying any overrides."""
    invocation = Invocation(command="git", args=[], stdin="", env={"EXISTING": "other"})

    with pytest.raises(UnexpectedCommandError) as error:
        apply_expectation_env(configured_double, invocation)

    assert str(error.value) == (
        "Invocation for 'git' provided conflicting environment values: EXISTING='other'"
    ), "Conflict message changed"
    assert invocation.env == {"EXISTING": "other"}, "Conflict mutated the invocation"


@pytest.mark.parametrize(
    "key",
    ["DB_PWD", "GITHUB_KEY", "API_TOKEN"],
    ids=["pwd-segment", "key-segment", "token-substring"],
)
def test_expectation_environment_conflict_masks_sensitive_values(key: str) -> None:
    """A sensitive conflict masks the invocation value and keeps the key visible."""
    expected_value = "expected-secret"
    provided_value = "invocation-secret"
    double = CmdMox().stub("git").with_env({key: expected_value})
    invocation = Invocation(command="git", args=[], stdin="", env={key: provided_value})

    with pytest.raises(UnexpectedCommandError) as error:
        apply_expectation_env(double, invocation)

    message = str(error.value)
    assert message == (
        "Invocation for 'git' provided conflicting environment values: "
        f"{key}='<redacted>'"
    ), "Sensitive conflict message shape changed"
    assert expected_value not in message, "Expected value leaked into the message"
    assert provided_value not in message, "Invocation value leaked into the message"
    assert invocation.env == {key: provided_value}, "Conflict mutated the invocation"
    assert double.expectation.env == {key: expected_value}, (
        "Conflict mutated the expectation"
    )


def test_expectation_environment_conflict_masks_only_sensitive_values() -> None:
    """A mixed conflict keeps benign values visible and masks sensitive ones."""
    provided_value = "invocation-secret"
    double = (
        CmdMox()
        .stub("git")
        .with_env({"DB_PWD": "expected-secret", "LOG_LEVEL": "debug"})
    )
    invocation = Invocation(
        command="git",
        args=[],
        stdin="",
        env={"DB_PWD": provided_value, "LOG_LEVEL": "info"},
    )

    with pytest.raises(UnexpectedCommandError) as error:
        apply_expectation_env(double, invocation)

    message = str(error.value)
    assert message.endswith("DB_PWD='<redacted>', LOG_LEVEL='info'"), (
        f"Mixed conflict message changed: {message!r}"
    )
    assert provided_value not in message, "Invocation value leaked into the message"
    assert invocation.env == {"DB_PWD": provided_value, "LOG_LEVEL": "info"}, (
        "Conflict mutated the invocation"
    )
    assert double.expectation.env == {
        "DB_PWD": "expected-secret",
        "LOG_LEVEL": "debug",
    }, "Conflict mutated the expectation"


def test_empty_expectation_environment_leaves_invocation_unchanged() -> None:
    """An expectation without overrides leaves the invocation environment alone."""
    double = CmdMox().stub("git")
    invocation = Invocation(command="git", args=[], stdin="", env={"OTHER": "kept"})

    assert apply_expectation_env(double, invocation) == {}, "Unexpected overrides"
    assert invocation.env == {"OTHER": "kept"}, "Invocation environment changed"
