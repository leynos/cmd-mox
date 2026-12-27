"""Controller ownership, failure propagation and journal boundaries."""

from __future__ import annotations

import typing as typ
from unittest import mock

if typ.TYPE_CHECKING:
    from pathlib import Path

import pytest

from cmd_mox import CmdMox, EnvironmentManager, Invocation, controller
from cmd_mox.errors import ExpectationConfigurationError, MissingEnvironmentError


def test_controller_journal_boundary() -> None:
    """A zero capacity cannot preserve even the latest invocation."""
    with pytest.raises(ValueError, match=r"^max_journal_entries must be positive$"):
        CmdMox(max_journal_entries=0)
    mox = CmdMox(max_journal_entries=1)
    double = mox.stub("first").returns()
    mox._handle_invocation(Invocation(command="first", args=[], stdin="", env={}))
    with pytest.raises(
        ExpectationConfigurationError, match="were discarded"
    ) as failure:
        double.in_order()
    assert str(failure.value) == (
        "Cannot mark 'first' in_order() after its calls were discarded; "
        "configure ordering before the first call or construct the controller "
        "with max_journal_entries=None"
    )


def test_environment_exception_context() -> None:
    """Forward the original exception triple to the owned environment."""
    environment = mock.MagicMock(spec=EnvironmentManager)
    mox = CmdMox(environment=environment)
    assert mox._runner._env_mgr is environment, "Runner lost controller environment"
    assert mox._entered is False, "Controller began entered"
    assert mox._fail_fast is False, "Unexpected opt-in to fail-fast mode"
    msg = "body"
    with pytest.raises(RuntimeError, match="body") as failure, mox:
        raise RuntimeError(msg)
    environment.__exit__.assert_called_once_with(
        RuntimeError, failure.value, failure.value.__traceback__
    )
    assert mox._entered is False, "Controller remained entered"


def test_failed_entry_resets_ownership() -> None:
    """Failure to enter must release the controller's ownership flag."""
    environment = mock.MagicMock(spec=EnvironmentManager)
    environment.__enter__.side_effect = RuntimeError("entry")
    mox = CmdMox(environment=environment)
    with pytest.raises(RuntimeError, match="entry"):
        mox.__enter__()
    assert mox._entered is False, "Failed entry retained ownership"


def test_server_callbacks_and_replay_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-initialized environment supplies both callbacks even before entry."""
    environment = mock.MagicMock(spec=EnvironmentManager)
    environment.shim_dir = tmp_path
    environment.socket_path = tmp_path / "server.sock"
    mox = CmdMox(environment=environment)
    with (
        mock.patch.object(controller, "CallbackIPCServer") as factory,
        mock.patch.object(controller._path_utils, "IS_WINDOWS", new=False),
    ):
        mox._start_ipc_server()
        factory.assert_called_once_with(
            environment.socket_path,
            mox._handle_invocation,
            mox._handle_passthrough_result,
        )
    with (
        mox,
        mock.patch.object(mox, "_start_ipc_server"),
        caplog.at_level("DEBUG", logger=controller.__name__),
    ):
        mox.replay()
        mox.replay()
    assert (
        "replay() called while already in REPLAY phase; ignoring" in caplog.messages
    ), "Missing duplicate replay diagnostic"


def test_uninitialized_server_message() -> None:
    """Explain why no server can start before setup."""
    with pytest.raises(
        MissingEnvironmentError, match=r"^Environment manager not initialised$"
    ):
        CmdMox()._start_ipc_server()


def test_verification_finalizers() -> None:
    """Run both finalizers and preserve the first exception and exit policy."""
    mox = CmdMox(verify_on_exit=True)

    def stop(*_args: object) -> typ.NoReturn:
        """Check that shutdown cannot recursively trigger verification."""
        assert mox._verify_on_exit is False, "Auto-verification still active"
        msg = "stop"
        raise RuntimeError(msg)

    with (
        mock.patch.object(mox, "__exit__", side_effect=stop),
        mock.patch.object(mox, "_finalize_recording_sessions") as finish,
        pytest.raises(RuntimeError, match="stop"),
    ):
        mox._finalize_after_verify()
    finish.assert_called_once_with()
    assert mox._verify_on_exit is True, "Exit policy was not restored"


def test_secondary_verification_traceback(caplog: pytest.LogCaptureFixture) -> None:
    """Keep verification traceback information when a body error takes priority."""
    mox = CmdMox()
    failure = ValueError("verify")
    with mock.patch.object(mox, "verify", side_effect=failure):
        mox._auto_verify(RuntimeError("body"))
    record = caplog.records[-1]
    assert record.exc_info is not None, "Lost secondary traceback"
    assert record.exc_info[1] is failure, "Logged the primary failure instead"
