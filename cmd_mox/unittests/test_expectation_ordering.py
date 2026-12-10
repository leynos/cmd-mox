"""Unit tests for expectation ordering through the controller."""

from __future__ import annotations

import contextlib
import typing as typ

import pytest

from cmd_mox import CmdMox, UnexpectedCommandError
from cmd_mox.unittests._env_helpers import shim_path

pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc
    import subprocess


def _dispatch_sequence(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
    configure: cabc.Callable[[CmdMox], None],
    sequence: cabc.Sequence[str],
) -> CmdMox:
    """Configure *mox*, replay it, and invoke each command in *sequence*."""
    mox = CmdMox()
    configure(mox)
    # Close the controller if a shim invocation raises before the caller can
    # take ownership for verification.
    with contextlib.ExitStack() as stack:
        stack.enter_context(mox)
        mox.replay()
        paths = {name: shim_path(mox.environment, name) for name in mox.mocks}
        for name in sequence:
            run([str(paths[name])], shell=False)
        stack.pop_all()
    return mox


def _configure_direct_order(mox: CmdMox) -> None:
    """Mark two expectations ordered through the expectation object."""
    mox.mock("first").returns(stdout="1").expectation.in_order()
    mox.mock("second").returns(stdout="2").expectation.in_order()


def test_direct_expectation_in_order_is_enforced(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Reversed calls fail when ordering is set directly on expectations."""
    mox = _dispatch_sequence(run, _configure_direct_order, ["second", "first"])

    with pytest.raises(UnexpectedCommandError):
        mox.verify()


def test_direct_expectation_in_order_accepts_creation_order(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Creation-order calls pass when ordering is set directly on expectations."""
    mox = _dispatch_sequence(run, _configure_direct_order, ["first", "second"])

    mox.verify()


def test_direct_expectation_any_order_excludes_a_double(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Clearing the flag after in_order() removes the double from the sequence."""

    def configure(mox: CmdMox) -> None:
        """Order both mocks, then clear the second one's flag directly."""
        mox.mock("first").returns(stdout="1").in_order()
        mox.mock("second").returns(stdout="2").in_order().expectation.any_order()

    mox = _dispatch_sequence(run, configure, ["second", "first"])

    mox.verify()


def test_double_any_order_excludes_a_double(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """The double-level any_order() removes a previously ordered mock."""

    def configure(mox: CmdMox) -> None:
        """Order both mocks, then clear the second one through the double."""
        mox.mock("first").returns(stdout="1").in_order()
        mox.mock("second").returns(stdout="2").in_order().any_order()

    mox = _dispatch_sequence(run, configure, ["second", "first"])

    mox.verify()


def test_ordered_verification_uses_double_creation_order(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """The verification sequence follows double creation, not in_order() calls."""

    def configure(mox: CmdMox) -> None:
        """Create the expected sequence first, then mark it ordered in reverse."""
        mox.mock("second").returns(stdout="2")
        mox.mock("first").returns(stdout="1")
        mox.mocks["first"].in_order()
        mox.mocks["second"].in_order()

    mox = _dispatch_sequence(run, configure, ["second", "first"])

    mox.verify()


def test_repeated_order_toggles_keep_creation_position(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """in_order().any_order().in_order() keeps the double's creation position."""

    def configure(mox: CmdMox) -> None:
        """Toggle the first-created double's flag after ordering the second."""
        mox.mock("first").returns(stdout="1")
        mox.mock("second").returns(stdout="2")
        mox.mocks["second"].in_order()
        mox.mocks["first"].in_order().any_order().in_order()

    mox = _dispatch_sequence(run, configure, ["first", "second"])

    mox.verify()


def test_ordered_times_two_precedes_the_next_double(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """An ordered times(2) double occupies two consecutive sequence slots."""

    def configure(mox: CmdMox) -> None:
        """Require two consecutive calls before the second ordered double."""
        mox.mock("first").returns(stdout="1").in_order().times(2)
        mox.mock("second").returns(stdout="2").in_order()

    mox = _dispatch_sequence(run, configure, ["first", "first", "second"])
    mox.verify()

    interleaved = _dispatch_sequence(run, configure, ["first", "second", "first"])
    with pytest.raises(UnexpectedCommandError):
        interleaved.verify()
