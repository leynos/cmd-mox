"""Snapshot coverage for environment masking in diagnostics.

The semantic assertions elsewhere pin *what* must be hidden. These snapshots
pin the exact rendered shape, so an accidental change to spacing, quoting, or
section order is visible in review. Every input is a fixed synthetic mapping;
nothing is drawn from the inherited process environment.
"""

from __future__ import annotations

import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from cmd_mox import Any
from cmd_mox.controller import CmdMox
from cmd_mox.domain import REDACTED_VALUE, Invocation, mask_env_mapping
from cmd_mox.errors import UnexpectedCommandError
from cmd_mox.response_policy import apply_expectation_env
from cmd_mox.verifiers import UnexpectedCommandVerifier

pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

#: Fixed synthetic values. They are intentionally not credential-shaped so a
#: reviewer can see exactly which positions were masked.
_PROVIDED_VALUE = "provided-value"
_RECORDED_VALUE = "recorded-value"
_EXPECTED_VALUE = "expected-value"

#: Distinctive synthetic credentials. Each form exercises a different rule:
#: a detached sensitive option, a detached short authentication option, and
#: URL userinfo.
_ACTUAL_OPTION_VALUE = "actual-token-397"
_EXPECTED_OPTION_VALUE = "expected-token-397"
_ACTUAL_LOGIN_VALUE = "actual-password-397"
_EXPECTED_LOGIN_VALUE = "expected-password-397"
_ACTUAL_URL_USERINFO = "actual-url-secret-397"
_EXPECTED_URL_USERINFO = "expected-url-secret-397"

_SYNTHETIC_VALUES = (
    _ACTUAL_OPTION_VALUE,
    _EXPECTED_OPTION_VALUE,
    _ACTUAL_LOGIN_VALUE,
    _EXPECTED_LOGIN_VALUE,
    _ACTUAL_URL_USERINFO,
    _EXPECTED_URL_USERINFO,
)


def _credential_arguments(token: str, password: str, url_secret: str) -> list[str]:
    """Return arguments spanning every structured credential form.

    Returns
    -------
    list[str]
        A token option, a curl ``-u`` credential, and URL userinfo.
    """
    return [
        "--token",
        token,
        "-u",
        f"alice:{password}",
        f"https://alice:{url_secret}@example.test/path",
    ]


def _actual_credential_arguments() -> list[str]:
    """Return the recorded call's credential arguments."""
    return _credential_arguments(
        _ACTUAL_OPTION_VALUE, _ACTUAL_LOGIN_VALUE, _ACTUAL_URL_USERINFO
    )


def _expected_credential_arguments() -> list[str]:
    """Return the expected call's credential arguments."""
    return _credential_arguments(
        _EXPECTED_OPTION_VALUE, _EXPECTED_LOGIN_VALUE, _EXPECTED_URL_USERINFO
    )


def _raised_message(
    error_type: type[BaseException],
    action: cabc.Callable[[], object],
) -> str:
    """Return the message raised by *action* for *error_type*.

    Returns
    -------
    str
        The exception's string form.
    """
    with pytest.raises(error_type) as error:
        action()
    return str(error.value)


def _conflict_message() -> str:
    """Return the message for a mixed sensitive and benign conflict.

    Returns
    -------
    str
        The rendered ``UnexpectedCommandError`` message.
    """
    double = (
        CmdMox()
        .stub("deploy")
        .with_env({"DB_PWD": _EXPECTED_VALUE, "LOG_LEVEL": "info"})
    )
    invocation = Invocation(
        command="deploy",
        args=[],
        stdin="",
        env={"DB_PWD": _PROVIDED_VALUE, "LOG_LEVEL": "debug"},
    )

    return _raised_message(
        UnexpectedCommandError,
        lambda: apply_expectation_env(double, invocation),
    )


def _verifier_message() -> str:
    """Return the verifier's rendered mismatch sections.

    Returns
    -------
    str
        The rendered ``UnexpectedCommandError`` message.
    """
    double = (
        CmdMox()
        .mock("deploy")
        .with_args("--flag")
        .with_env({"DOCKER_AUTH_CONFIG": _EXPECTED_VALUE})
    )
    invocation = Invocation(
        command="deploy",
        args=["--flag"],
        stdin="",
        env={"DOCKER_AUTH_CONFIG": _RECORDED_VALUE},
    )

    return _raised_message(
        UnexpectedCommandError,
        lambda: UnexpectedCommandVerifier().verify([invocation], {"deploy": double}),
    )


def _spy_message() -> str:
    """Return the spy assertion's rendered env comparison.

    Returns
    -------
    str
        The rendered ``AssertionError`` message.
    """
    double = CmdMox().spy("deploy")
    double.invocations.append(
        Invocation(
            command="deploy",
            args=[],
            stdin="",
            env={"DB_PWD": _RECORDED_VALUE, "LOG_LEVEL": "debug"},
        )
    )

    return _raised_message(
        AssertionError,
        lambda: double.assert_called_with(
            env={"DB_PWD": _EXPECTED_VALUE, "LOG_LEVEL": "debug"}
        ),
    )


def _argument_verifier_message() -> str:
    """Return the verifier's rendered exact-argument mismatch.

    Returns
    -------
    str
        The rendered ``UnexpectedCommandError`` message.
    """
    double = CmdMox().mock("curl").with_args(*_expected_credential_arguments())
    invocation = Invocation(
        command="curl",
        args=_actual_credential_arguments(),
        stdin="",
        env={},
    )

    return _raised_message(
        UnexpectedCommandError,
        lambda: UnexpectedCommandVerifier().verify([invocation], {"curl": double}),
    )


def _matcher_rejection_message() -> str:
    """Return the verifier's rendered matcher rejection.

    Returns
    -------
    str
        The rendered ``UnexpectedCommandError`` message.
    """
    double = CmdMox().mock("curl").with_matching_args(Any(), _EXPECTED_OPTION_VALUE)
    invocation = Invocation(
        command="curl", args=["--token", _ACTUAL_OPTION_VALUE], stdin="", env={}
    )

    return _raised_message(
        UnexpectedCommandError,
        lambda: UnexpectedCommandVerifier().verify([invocation], {"curl": double}),
    )


def _spy_assert_called_with_message() -> str:
    """Return the spy assertion's rendered argument comparison.

    Returns
    -------
    str
        The rendered ``AssertionError`` message.
    """
    double = CmdMox().spy("curl")
    double.invocations.append(
        Invocation(
            command="curl",
            args=_actual_credential_arguments(),
            stdin="",
            env={},
        )
    )

    return _raised_message(
        AssertionError,
        lambda: double.assert_called_with(*_expected_credential_arguments()),
    )


def _spy_assert_not_called_message() -> str:
    """Return the spy assertion's rendered last-call summary.

    Returns
    -------
    str
        The rendered ``AssertionError`` message.
    """
    double = CmdMox().spy("curl")
    double.invocations.append(
        Invocation(
            command="curl",
            args=_actual_credential_arguments(),
            stdin="",
            env={"DB_PWD": "env-secret-397", "LOG_LEVEL": "debug"},
        )
    )

    return _raised_message(AssertionError, double.assert_not_called)


def _invocation_repr_message() -> str:
    """Return the rendered ``Invocation`` representation.

    Returns
    -------
    str
        The repr containing masked arguments and environment values.
    """
    return repr(
        Invocation(
            command="curl",
            args=_actual_credential_arguments(),
            stdin="",
            env={"DB_PWD": "env-secret-397", "LOG_LEVEL": "debug"},
        )
    )


def test_conflict_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """The conflict message hides the secret and keeps the benign value."""
    message = _conflict_message()

    assert message == snapshot
    assert _PROVIDED_VALUE not in message, "Invocation value leaked"
    assert _EXPECTED_VALUE not in message, "Expected value leaked"
    assert "LOG_LEVEL='debug'" in message, "Benign value was hidden"


def test_verifier_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """The verifier sections hide both values and keep the reason."""
    message = _verifier_message()

    assert message == snapshot
    assert _RECORDED_VALUE not in message, "Recorded value leaked"
    assert _EXPECTED_VALUE not in message, "Expected value leaked"


def test_spy_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """The spy assertion hides both values and records raw data untouched."""
    message = _spy_message()

    assert message == snapshot
    assert _RECORDED_VALUE not in message, "Recorded value leaked"
    assert _EXPECTED_VALUE not in message, "Expected value leaked"
    assert mask_env_mapping({"DB_PWD": _RECORDED_VALUE}) == {
        "DB_PWD": REDACTED_VALUE
    }, "The helper no longer masks what the message masks"


def _assert_no_credentials(message: str) -> None:
    """Assert that no synthetic credential appears in *message*."""
    for secret in _SYNTHETIC_VALUES:
        assert secret not in message, f"credential {secret!r} leaked"


def test_argument_verifier_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """The verifier masks exact arguments in Expected, Actual, and Reason."""
    message = _argument_verifier_message()

    assert message == snapshot
    _assert_no_credentials(message)
    assert message.count(REDACTED_VALUE) >= 6, (
        "every credential occurrence must render the shared token"
    )


def test_matcher_rejection_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """A matcher rejection masks both the call and the expected literal."""
    message = _matcher_rejection_message()

    assert message == snapshot
    assert _ACTUAL_OPTION_VALUE not in message, "actual token leaked"
    assert _EXPECTED_OPTION_VALUE not in message, "expected token leaked"
    assert REDACTED_VALUE in message


def test_spy_assert_called_with_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """assert_called_with masks both compared argument tuples."""
    message = _spy_assert_called_with_message()

    assert message == snapshot
    _assert_no_credentials(message)
    assert message.count(REDACTED_VALUE) >= 6, (
        "both tuples must render every credential position"
    )


def test_spy_assert_not_called_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """assert_not_called masks the last arguments and the environment."""
    message = _spy_assert_not_called_message()

    assert message == snapshot
    _assert_no_credentials(message)
    assert "env-secret-397" not in message, "environment secret leaked"
    assert f"env={{'DB_PWD': '{REDACTED_VALUE}', 'LOG_LEVEL': 'debug'}}" in message, (
        "the environment must keep its benign value and mask the secret"
    )


def test_invocation_repr_message_snapshot(snapshot: SnapshotAssertion) -> None:
    """The Invocation repr masks arguments and environment under one token."""
    message = _invocation_repr_message()

    assert message == snapshot
    _assert_no_credentials(message)
    assert "env-secret-397" not in message, "environment secret leaked"
    assert f"'DB_PWD': '{REDACTED_VALUE}'" in message, "environment value not masked"
    assert "'LOG_LEVEL': 'debug'" in message, "benign environment value disappeared"
