"""Tests covering verification error reporting."""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.controller import CmdMox
from cmd_mox.errors import UnexpectedCommandError, UnfulfilledExpectationError
from cmd_mox.ipc import Invocation
from cmd_mox.unittests._env_helpers import shim_path
from cmd_mox.verifiers import UnexpectedCommandVerifier

pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc
    import subprocess


def _assert_message_contains(
    excinfo: pytest.ExceptionInfo[BaseException], *fragments: str
) -> None:
    """Assert the captured exception message contains every fragment.

    Parameters
    ----------
    excinfo : pytest.ExceptionInfo
        Exception information captured by ``pytest.raises``.
    *fragments : str
        Substrings that must all appear in the rendered message.
    """
    message = str(excinfo.value)
    for fragment in fragments:
        assert fragment in message, f"{fragment!r} missing from {message!r}"


def test_unexpected_invocation_message_includes_diff(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Mismatched arguments surface in the verification error message."""
    mox = CmdMox()
    mox.mock("git").with_args("status")
    mox.__enter__()
    mox.replay()

    path = shim_path(mox.environment, "git")
    run([str(path), "commit"], shell=False)

    with pytest.raises(UnexpectedCommandError) as excinfo:
        mox.verify()

    _assert_message_contains(
        excinfo,
        "Unexpected command invocation.",
        "git('status')",
        "git('commit')",
    )


def test_expectation_mismatch_masks_segment_sensitive_env_values() -> None:
    """Environment mismatches never render secret values anywhere in the message.

    ``DB_PWD`` is a segment-style key that the former substring-only verifier
    vocabulary left in the clear. The Expected, Actual, and Reason sections must
    all mask it so the whole diagnostic is safe to paste into a bug report.
    """
    expected_value = "expected-db-secret"
    recorded_value = "actual-db-secret"
    mox = CmdMox()
    double = mox.mock("deploy").with_args("--flag").with_env({"DB_PWD": expected_value})
    invocation = Invocation(
        command="deploy",
        args=["--flag"],
        stdin="",
        env={"DB_PWD": recorded_value},
    )

    with pytest.raises(UnexpectedCommandError) as excinfo:
        UnexpectedCommandVerifier().verify([invocation], {"deploy": double})

    message = str(excinfo.value)
    _assert_message_contains(excinfo, "env={'DB_PWD': '<redacted>'}", "Reason")
    assert expected_value not in message, "Expected value leaked into the message"
    assert recorded_value not in message, "Recorded value leaked into the message"


def test_unfulfilled_expectation_message_includes_counts(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Unfulfilled expectations report expected and observed call counts."""
    mox = CmdMox()
    mox.mock("sync").returns(stdout="ok").times(2)
    mox.__enter__()
    mox.replay()

    path = shim_path(mox.environment, "sync")
    run([str(path)], shell=False)

    with pytest.raises(UnfulfilledExpectationError) as excinfo:
        mox.verify()

    _assert_message_contains(
        excinfo,
        "Unfulfilled expectation.",
        "expected calls=2",
        "1 (expected 2)",
    )


def test_order_violation_reports_first_mismatch(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Ordered expectations report the first mismatching position."""
    mox = CmdMox()
    mox.mock("first").with_args("a").returns(stdout="1").in_order()
    mox.mock("second").with_args("b").returns(stdout="2").in_order()
    mox.__enter__()
    mox.replay()

    shim_first = shim_path(mox.environment, "first")
    shim_second = shim_path(mox.environment, "second")
    run([str(shim_second), "b"], shell=False)
    run([str(shim_first), "a"], shell=False)

    with pytest.raises(UnexpectedCommandError) as excinfo:
        mox.verify()

    _assert_message_contains(
        excinfo,
        "Ordered expectation violated.",
        "position 1",
        "first",
        "second",
    )


def test_extra_invocation_reports_count(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Extra invocations report the observed call count."""
    mox = CmdMox()
    mox.mock("echo").returns(stdout="ok").times(1)
    mox.__enter__()
    mox.replay()

    path = shim_path(mox.environment, "echo")
    run([str(path)], shell=False)
    run([str(path)], shell=False)

    with pytest.raises(UnexpectedCommandError) as excinfo:
        mox.verify()

    # The count and the final call are the parts users act on; assert their
    # rendered values rather than only the section headings.
    _assert_message_contains(
        excinfo,
        "Unexpected additional invocation.",
        "Observed calls:\n  2",
        "Last call:\n  echo()",
    )


def test_unused_ordered_stub_fails_verification() -> None:
    """An ordered stub still occupies its place even when never called."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.stub("orphan").returns(stdout="unused").in_order()
        mox.replay()

        with pytest.raises(UnfulfilledExpectationError):
            mox.verify()


def test_unused_ordinary_stub_passes_verification() -> None:
    """Ordinary stubs answer calls but are never count-verified."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.stub("orphan").returns(stdout="unused")
        mox.replay()

        mox.verify()


def test_ordered_stub_order_is_enforced_when_counts_match(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Ordered stubs fail on reversed order even when each was called once."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.stub("first").returns(stdout="1").in_order()
        mox.stub("second").returns(stdout="2").in_order()
        mox.replay()

        run([str(shim_path(mox.environment, "second"))], shell=False)
        run([str(shim_path(mox.environment, "first"))], shell=False)

        with pytest.raises(UnexpectedCommandError) as excinfo:
            mox.verify()

    _assert_message_contains(excinfo, "Ordered expectation violated.", "position 1")
