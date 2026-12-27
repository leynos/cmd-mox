"""pytest-bdd steps focused on controller lifecycle orchestration."""

from __future__ import annotations

import contextlib
import os
import typing as typ
from pathlib import Path

import pytest
from pytest_bdd import given, parsers, then, when

from cmd_mox.controller import CmdMox, Phase
from cmd_mox.environment import EnvironmentManager
from cmd_mox.errors import (
    MissingEnvironmentError,
    UnexpectedCommandError,
    UnfulfilledExpectationError,
    VerificationError,
)
from cmd_mox.ipc import CallbackNamedPipeServer
from tests.helpers.controller import enter_replay_and_raise

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_ERROR_TYPES: dict[str, type[VerificationError]] = {
    "UnexpectedCommandError": UnexpectedCommandError,
    "UnfulfilledExpectationError": UnfulfilledExpectationError,
    "VerificationError": VerificationError,
}


@contextlib.contextmanager
def _controller_context(
    *,
    fail_fast: bool = False,
    max_journal_entries: int | None = None,
) -> cabc.Generator[CmdMox]:
    """Yield a controller configured by the given options and tear it down."""
    mox = CmdMox(fail_fast=fail_fast, max_journal_entries=max_journal_entries)
    try:
        yield mox
    finally:
        # Ensure cleanup even if the test raises.
        if mox._entered:
            mox.__exit__(None, None, None)


@given("a CmdMox controller", target_fixture="mox")
def create_controller() -> cabc.Iterator[CmdMox]:
    """Create a fresh CmdMox instance with proper cleanup.

    Yields
    ------
    CmdMox
        A fresh controller instance that will be cleaned up after the test.
    """
    with _controller_context() as mox:
        yield mox


@given("a CmdMox controller with fail-fast enabled", target_fixture="mox")
def create_fail_fast_controller() -> cabc.Iterator[CmdMox]:
    """Create a controller that rejects definite mock mismatches at call time.

    Yields
    ------
    CmdMox
        A fail-fast controller that will be cleaned up after the test.
    """
    with _controller_context(fail_fast=True) as mox:
        yield mox


@given(
    parsers.cfparse("a CmdMox controller with max journal size {size:d}"),
    target_fixture="mox",
)
def create_controller_with_limit(size: int) -> cabc.Iterator[CmdMox]:
    """Create a CmdMox instance with bounded journal and proper cleanup.

    Parameters
    ----------
    size : int
        Maximum number of journal entries to retain.

    Yields
    ------
    CmdMox
        A controller instance with the specified journal size limit.
    """
    with _controller_context(max_journal_entries=size) as mox:
        yield mox


@given(parsers.cfparse('the command "{cmd}" is registered without a double'))
def register_command_without_double(mox: CmdMox, cmd: str) -> None:
    """Register *cmd* so its shim routes to the controller without a double."""
    mox.register_command(cmd)


@given(
    parsers.cfparse("creating a CmdMox controller with max journal size {size:d} fails")
)
def create_controller_with_limit_fails(size: int) -> None:
    """Assert constructing a controller with invalid journal size fails."""
    with pytest.raises(ValueError, match="max_journal_entries must be positive"):
        CmdMox(max_journal_entries=size)


@given("replay startup is interrupted by KeyboardInterrupt")
def interrupt_replay_startup(monkeypatch: pytest.MonkeyPatch, mox: CmdMox) -> None:
    """Simulate Ctrl+C during replay startup by raising ``KeyboardInterrupt``."""

    def raise_interrupt() -> None:
        """Raise KeyboardInterrupt to simulate Ctrl+C during replay startup."""
        raise KeyboardInterrupt

    monkeypatch.setattr(mox, "_start_ipc_server", raise_interrupt)


@given("the replay environment is invalidated during startup")
def invalidate_environment(monkeypatch: pytest.MonkeyPatch, mox: CmdMox) -> None:
    """Cause environment attributes to disappear after preflight checks."""
    original = mox._check_replay_preconditions

    def tampered() -> None:
        """Run the real preflight checks, then clear the shim and socket paths."""
        original()
        env = mox.environment
        assert env is not None, "Environment manager should exist"
        env.shim_dir = None
        env.socket_path = None

    monkeypatch.setattr(mox, "_check_replay_preconditions", tampered)


@when("I replay the controller", target_fixture="mox_stack")
def replay_controller(mox: CmdMox) -> contextlib.ExitStack:
    """Enter replay mode within a context manager.

    Returns
    -------
    contextlib.ExitStack
        The stack holding the entered controller context.
    """
    stack = contextlib.ExitStack()
    stack.enter_context(mox)
    mox.replay()
    return stack


@when("I replay the controller again")
def replay_controller_again(mox: CmdMox, mox_stack: contextlib.ExitStack) -> None:
    """Invoke replay() again while the replay context is already active."""
    del mox_stack
    mox.replay()


@when(
    "I replay the controller expecting a missing environment error",
    target_fixture="replay_error",
)
def replay_controller_missing_env(mox: CmdMox) -> MissingEnvironmentError:
    """Attempt replay expecting :class:`MissingEnvironmentError`.

    Returns
    -------
    MissingEnvironmentError
        The exception raised by the failed replay attempt.
    """
    with contextlib.ExitStack() as stack:
        stack.enter_context(mox)
        with pytest.raises(MissingEnvironmentError) as excinfo:
            mox.replay()
    return excinfo.value


@when(
    "I replay the controller expecting an interrupt",
    target_fixture="replay_interruption_state",
)
def replay_controller_interrupt(mox: CmdMox) -> dict[str, object]:
    """Run replay() and capture cleanup details when startup aborts.

    Returns
    -------
    dict[str, object]
        The shim directory, socket path, and active environment manager
        observed at the point of interruption.
    """
    env = mox.environment
    assert env is not None, "Replay environment was not initialised"

    # KeyboardInterrupt aborts replay() before a matching exit would normally
    # run, so the context is entered without also registering the exit here;
    # the assertions below verify the controller's own failure cleanup.
    contextlib.ExitStack().enter_context(mox)
    assert env.shim_dir is not None, "Replay environment was not initialised"
    assert env.socket_path is not None, "Replay environment was not initialised"
    shim_dir = Path(env.shim_dir)
    socket_path = Path(env.socket_path)
    assert shim_dir.exists(), "Expected shim_dir.exists()"

    with pytest.raises(KeyboardInterrupt):
        mox.replay()

    return {
        "shim_dir": shim_dir,
        "socket_path": socket_path,
        "manager_active": EnvironmentManager.get_active_manager(),
    }


@when("I verify the controller")
def verify_controller(mox: CmdMox, mox_stack: contextlib.ExitStack) -> None:
    """Invoke verification and close context."""
    try:
        mox.verify()
    finally:
        mox_stack.close()


@when(
    parsers.cfparse("I verify the controller expecting an {error_name}"),
    target_fixture="verification_error",
)
def verify_controller_expect_error(
    mox: CmdMox, mox_stack: contextlib.ExitStack, error_name: str
) -> VerificationError:
    """Invoke verification expecting a specific error type.

    Returns
    -------
    VerificationError
        The exception raised by the failed verification.

    Raises
    ------
    ValueError
        If *error_name* is not a recognised verification error type.
    """
    error_type = _ERROR_TYPES.get(error_name)
    if error_type is None:  # pragma: no cover - invalid feature configuration
        msg = f"Unknown verification error type: {error_name}"
        raise ValueError(msg)
    try:
        with pytest.raises(error_type) as excinfo:
            mox.verify()
    finally:
        mox_stack.close()
    return excinfo.value


@when("the replay body raises an error", target_fixture="body_failure_state")
def replay_body_raises(mox: CmdMox) -> dict[str, object]:
    """Enter replay, raise a body error, and capture the propagating exception.

    Returns
    -------
    dict[str, object]
        The propagating exception and the controller state after teardown.
    """
    body_error = RuntimeError("body boom")
    with pytest.raises(RuntimeError, match="body boom") as excinfo:
        enter_replay_and_raise(mox, body_error)
    return {
        "error": excinfo.value,
        "phase": mox.phase,
        "entered": mox._entered,
        "active_manager": EnvironmentManager.get_active_manager(),
    }


@then("the body error should note the verification failure")
def assert_body_error_note(body_failure_state: dict[str, object]) -> None:
    """Assert the body error carries the suppressed verification failure."""
    error = typ.cast("BaseException", body_failure_state["error"])
    notes = getattr(error, "__notes__", [])
    assert len(notes) == 1, notes
    assert notes[0].startswith("cmd-mox verification also failed: "), notes
    assert "Not all fixture recordings were consumed during replay" in notes[0], notes


@then("the controller should be verified and cleaned up")
def assert_controller_verified_and_cleaned(
    body_failure_state: dict[str, object],
) -> None:
    """Assert verification completed and the environment was restored."""
    assert body_failure_state["phase"] is Phase.VERIFY, "phase must be VERIFY"
    assert body_failure_state["entered"] is False, "controller must be exited"
    assert body_failure_state["active_manager"] is None, "environment must be restored"


@then("the controller should use the Windows named pipe server")
def assert_windows_named_pipe_server(mox: CmdMox) -> None:
    """Assert the controller swaps to the named pipe transport on Windows."""
    if os.name != "nt":  # pragma: no cover - guarded by feature preconditions
        pytest.skip("Named pipe assertions only apply on Windows")
    server = mox._server
    assert isinstance(server, CallbackNamedPipeServer), server
