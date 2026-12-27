"""Step definitions for CommandDouble.record() BDD scenarios."""

from __future__ import annotations

import typing as typ

import pytest
from pytest_bdd import given, then, when

from cmd_mox.controller import CmdMox

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cmd_mox.test_doubles import CommandDouble


@given("a CmdMox controller", target_fixture="mox")
def create_controller() -> cabc.Generator[CmdMox, None, None]:
    """Create a fresh CmdMox controller with proper cleanup.

    Yields
    ------
    CmdMox
        A fresh controller instance that will be cleaned up after the test.
    """
    mox = CmdMox()
    try:
        yield mox
    finally:
        # Ensure cleanup even if the test raises
        if mox._entered:
            mox.__exit__(None, None, None)


@given('a spy for "git" with passthrough enabled', target_fixture="spy")
def spy_with_passthrough(mox: CmdMox) -> CommandDouble:
    """Create a spy with passthrough mode enabled.

    Returns
    -------
    CommandDouble
        A git spy with passthrough enabled.
    """
    return mox.spy("git").passthrough()


@given('a spy for "git" without passthrough', target_fixture="spy")
def spy_without_passthrough(mox: CmdMox) -> CommandDouble:
    """Create a spy without passthrough mode.

    Returns
    -------
    CommandDouble
        A git spy without passthrough enabled.
    """
    return mox.spy("git")


@when("record is called with a fixture path", target_fixture="spy_after_record")
def call_record(spy: CommandDouble, tmp_path: Path) -> CommandDouble:
    """Call record() with a temporary fixture path.

    Returns
    -------
    CommandDouble
        The spy with a recording session attached.
    """
    return spy.record(tmp_path / "fixture.json")


@when("record is called without passthrough it raises ValueError")
def call_record_raises(spy: CommandDouble, tmp_path: Path) -> None:
    """Attempt to call record() and verify it raises ValueError."""
    with pytest.raises(ValueError, match=r"record.*requires passthrough"):
        spy.record(tmp_path / "fixture.json")


@then("the spy has a recording session attached")
def spy_has_session(spy_after_record: CommandDouble) -> None:
    """Assert the spy has a recording session attached."""
    assert spy_after_record.has_recording_session is True, (
        "spy_after_record.has_recording_session should be True"
    )


@then("the recording session is started")
def session_is_started(spy_after_record: CommandDouble) -> None:
    """Assert the recording session has been started."""
    session = spy_after_record.recording_session
    assert session is not None, "session should not be None"
    assert session.is_started is True, "session.is_started should be True"
