"""Unit tests for :mod:`cmd_mox.controller` - lifecycle and phase management."""

from __future__ import annotations

import dataclasses as dc
import logging
import typing as typ

import pytest

from cmd_mox.controller import CmdMox, Phase
from cmd_mox.environment import EnvironmentManager
from cmd_mox.errors import LifecycleError, VerificationError
from cmd_mox.unittests._env_helpers import (
    require_shim_dir,
    require_socket_path,
    shim_path,
)
from tests.helpers.controller import enter_replay_and_raise
from tests.helpers.fixtures import write_minimal_replay_fixture

pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    import collections.abc as cabc
    import subprocess
    from pathlib import Path


def test_cmdmox_replay_verify_out_of_order(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Replay is idempotent in replay phase and strict elsewhere."""
    mox = CmdMox()
    with pytest.raises(LifecycleError):
        mox.verify()
    mox.stub("foo").returns(stdout="bar")
    mox.__enter__()
    mox.replay()
    cmd_path = shim_path(mox.environment, "foo")
    run([str(cmd_path)])
    assert len(mox.journal) == 1
    # Second replay() must be a no-op: phase stays REPLAY and the
    # journal is not cleared (a real restart calls journal.clear()).
    mox.replay()
    assert mox.phase is Phase.REPLAY
    assert len(mox.journal) == 1
    mox.verify()
    with pytest.raises(LifecycleError):
        mox.verify()
    with pytest.raises(LifecycleError):
        mox.replay()


def test_phase_property_tracks_lifecycle() -> None:
    """The phase property reflects lifecycle transitions."""
    mox = CmdMox()
    assert mox.phase is Phase.RECORD

    mox.__enter__()
    mox.replay()
    assert mox.phase is Phase.REPLAY

    mox.verify()
    assert mox.phase is Phase.VERIFY


def test_require_phase_mismatch() -> None:
    """_require_phase raises when current phase does not match."""
    mox = CmdMox()
    with pytest.raises(LifecycleError, match="not in 'replay' phase"):
        mox._require_phase(Phase.REPLAY, "replay")


def test_verify_in_record_phase_appends_lifecycle_hint() -> None:
    """A configured lifecycle hint follows the phase error message."""
    mox = CmdMox(
        lifecycle_hint=(
            "Pass --no-cmd-mox-auto-lifecycle to drive the lifecycle manually."
        )
    )

    with pytest.raises(
        LifecycleError,
        match=r"Cannot call verify\(\): not in 'replay' phase.*"
        r"--no-cmd-mox-auto-lifecycle",
    ):
        mox.verify()


def test_replay_preconditions_append_lifecycle_hint() -> None:
    """A configured hint is also added to the not-entered error."""
    mox = CmdMox(
        lifecycle_hint="Pass --no-cmd-mox-auto-lifecycle to continue manually."
    )

    with pytest.raises(
        LifecycleError,
        match=r"without entering context.*--no-cmd-mox-auto-lifecycle",
    ):
        mox.replay()


def test_context_manager_auto_verify(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Exiting the context automatically calls verify."""
    mox = CmdMox()
    mox.stub("hi").returns(stdout="hello")
    with mox:
        mox.replay()
        cmd_path = shim_path(mox.environment, "hi")
        run([str(cmd_path)])

    with pytest.raises(LifecycleError):
        mox.verify()


def test_replay_after_exit_without_verify_raises() -> None:
    """Replay after context exit without verify must raise.

    When ``verify_on_exit=False`` the context manager tears down the
    IPC server and clears ``_entered`` but leaves the phase as
    ``REPLAY``.  A subsequent ``replay()`` call must not be treated as
    an idempotent no-op; it should raise because the context is no
    longer active.

    """
    mox = CmdMox(verify_on_exit=False)
    mox.stub("dummy").returns(stdout="ok")
    with mox:
        mox.replay()
    # Context exited: server stopped, _entered=False, phase still REPLAY.
    with pytest.raises(LifecycleError):
        mox.replay()


def test_replay_cleans_up_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup must run even when replay is interrupted by BaseException."""
    mox = CmdMox()
    env = mox.environment
    assert env is not None

    mox.__enter__()
    assert env.shim_dir is not None
    assert env.socket_path is not None
    shim_dir = require_shim_dir(env)
    socket_path = require_socket_path(env)
    assert shim_dir.exists()

    def raise_interrupt() -> None:
        """Raise KeyboardInterrupt to simulate Ctrl-C during replay startup."""
        raise KeyboardInterrupt

    monkeypatch.setattr(mox, "_start_ipc_server", raise_interrupt)

    with pytest.raises(KeyboardInterrupt):
        mox.replay()

    assert EnvironmentManager.get_active_manager() is None
    assert not shim_dir.exists()
    assert not socket_path.exists()
    assert not mox._entered


def test_verify_cleans_up_when_recording_finalize_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IPC server stops and environment restores despite recording errors.

    Regression: if recording session finalization and environment cleanup
    share the same finally block without independent guarding, an I/O
    error during fixture persistence prevents mandatory IPC shutdown and
    environment restoration.
    """
    mox = CmdMox()
    mox.stub("dummy").returns(stdout="ok")
    mox.__enter__()
    mox.replay()

    def _boom() -> None:
        """Raise OSError to simulate a failed recording finalization."""
        raise OSError("boom")

    monkeypatch.setattr(mox, "_finalize_recording_sessions", _boom)

    with pytest.raises(OSError, match="boom"):
        mox.verify()

    # Mandatory cleanup must have happened despite the OSError.
    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.VERIFY


def test_verify_cleans_up_when_replay_consumption_verification_raises(
    tmp_path: Path,
) -> None:
    """Replay verification failures must not skip controller teardown."""
    mox = CmdMox()
    fixture_path = write_minimal_replay_fixture(tmp_path)
    mox.spy("git").replay(fixture_path)
    mox.__enter__()
    mox.replay()

    with pytest.raises(
        VerificationError,
        match="Not all fixture recordings were consumed during replay",
    ):
        mox.verify()

    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.VERIFY


def _make_unconsumed_replay_mox(tmp_path: Path) -> CmdMox:
    """Build a controller whose attached replay fixture is left unconsumed."""
    mox = CmdMox()
    mox.spy("git").replay(write_minimal_replay_fixture(tmp_path))
    return mox


@dc.dataclass(frozen=True)
class _FrozenBodyError(Exception):
    """Exception whose frozen dataclass rejects note attachment."""

    reason: str


def test_exit_keeps_frozen_body_exception_when_note_fails(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A note-attachment failure cannot replace the body exception."""
    mox = _make_unconsumed_replay_mox(tmp_path)
    body_error = _FrozenBodyError("body boom")
    caplog.set_level(logging.WARNING, logger="cmd_mox.controller")

    with pytest.raises(_FrozenBodyError) as excinfo:
        enter_replay_and_raise(mox, body_error)

    assert excinfo.value is body_error
    assert not hasattr(body_error, "__notes__")
    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "cmd_mox.controller" and record.levelno == logging.WARNING
    ]
    assert len(warning_messages) == 1
    assert "cmd-mox verification also failed:" in warning_messages[0]


def test_exit_notes_verification_failure_on_body_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A propagating body error carries the suppressed verification failure."""
    mox = _make_unconsumed_replay_mox(tmp_path)
    body_error = RuntimeError("body boom")
    verify_calls: list[int] = []
    verify_errors: list[Exception] = []
    original_verify = mox.verify

    def counting_verify() -> None:
        """Run the real verification and record its failure."""
        verify_calls.append(1)
        try:
            original_verify()
        except Exception as err:
            verify_errors.append(err)
            raise

    monkeypatch.setattr(mox, "verify", counting_verify)
    caplog.set_level(logging.WARNING, logger="cmd_mox.controller")

    with pytest.raises(RuntimeError, match="body boom") as excinfo:
        enter_replay_and_raise(mox, body_error)

    assert excinfo.value is body_error
    assert verify_calls == [1]
    assert len(verify_errors) == 1
    verification_error = verify_errors[0]
    assert isinstance(verification_error, VerificationError)
    expected_note = f"cmd-mox verification also failed: {verification_error}"
    assert body_error.__notes__ == [expected_note]
    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "cmd_mox.controller" and record.levelno == logging.WARNING
    ]
    assert warning_messages == [expected_note]
    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.VERIFY
    assert mox._server is None


def test_exit_auto_verify_raises_verification_error_without_body_failure(
    tmp_path: Path,
) -> None:
    """Verification remains the primary error when the body succeeded."""
    mox = _make_unconsumed_replay_mox(tmp_path)

    with (
        pytest.raises(
            VerificationError,
            match="Not all fixture recordings were consumed during replay",
        ) as excinfo,
        mox,
    ):
        mox.replay()

    assert getattr(excinfo.value, "__notes__", []) == []
    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.VERIFY


def test_exit_with_verify_on_exit_disabled_keeps_body_exception_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabling auto-verification leaves the body error and phase untouched."""
    mox = CmdMox(verify_on_exit=False)
    # Leave the expectation unfulfilled so a stray verify() call would fail.
    mox.mock("late").returns(stdout="unused")
    body_error = RuntimeError("body boom")
    verify_calls: list[int] = []
    original_verify = mox.verify

    def counting_verify() -> None:
        """Run the real verification if called and record the attempt."""
        verify_calls.append(1)
        original_verify()

    monkeypatch.setattr(mox, "verify", counting_verify)

    with pytest.raises(RuntimeError, match="body boom") as excinfo:
        enter_replay_and_raise(mox, body_error)

    assert excinfo.value is body_error
    assert verify_calls == []
    assert getattr(body_error, "__notes__", []) == []
    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.REPLAY


def test_exit_auto_verify_success_enters_verify_phase(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """A successful automatic verification leaves the controller verified."""
    mox = CmdMox()
    mox.mock("hi").returns(stdout="ok")

    with mox:
        mox.replay()
        run([str(shim_path(mox.environment, "hi"))])

    assert EnvironmentManager.get_active_manager() is None
    assert not mox._entered
    assert mox.phase is Phase.VERIFY


@pytest.mark.parametrize(
    ("verify_on_exit", "phase", "expected"),
    [
        pytest.param(True, Phase.RECORD, False, id="record-phase"),
        pytest.param(True, Phase.REPLAY, True, id="replay-phase"),
        pytest.param(True, Phase.VERIFY, False, id="verify-phase"),
        pytest.param(False, Phase.REPLAY, False, id="verification-disabled"),
    ],
)
def test_should_auto_verify_requires_flag_and_replay_phase(
    *,
    verify_on_exit: bool,
    phase: Phase,
    expected: bool,
) -> None:
    """The auto-verification query depends only on the flag and phase."""
    mox = CmdMox(verify_on_exit=verify_on_exit)
    mox._phase = phase

    assert mox._should_auto_verify() is expected
