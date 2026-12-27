"""Exit cleanup tests for :class:`EnvironmentManager`."""

from __future__ import annotations

import logging
import math
import os
import shutil
from pathlib import Path
from unittest import mock

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import CleanupError, EnvironmentManager


def test_exit_clears_the_active_marker_and_timeout() -> None:
    """Exit clears thread-local state and any stored timeout override."""
    manager = EnvironmentManager()

    with manager:
        manager.export_ipc_environment(timeout=3.0)
        assert manager.ipc_timeout is not None, "the timeout must be stored"
        assert math.isclose(manager.ipc_timeout, 3.0), (
            "the stored timeout must be the exported one"
        )

    assert manager.ipc_timeout is None, "exit must clear the stored timeout"
    assert EnvironmentManager.get_active_manager() is None, (
        "exit must clear the active manager"
    )
    assert manager._orig_env is None, "exit must clear the environment snapshot"


@pytest.mark.parametrize("case", ["created-only", "shim-only"])
def test_cleanup_skips_when_only_one_directory_is_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """A single set path is not treated as a mismatched replacement."""
    created = tmp_path / "created"
    created.mkdir()
    shim = tmp_path / "shim"
    shim.mkdir()
    created_is_set = case == "created-only"
    manager = EnvironmentManager()
    manager._created_dir = created if created_is_set else None
    manager.shim_dir = None if created_is_set else shim
    expected_shim = None if created_is_set else shim
    cleanup_errors: list[CleanupError] = []

    with caplog.at_level(logging.WARNING):
        manager._cleanup_temporary_directory(cleanup_errors)

    assert cleanup_errors == [], "cleanup must record no errors"
    assert manager._created_dir is None, "the created directory must be cleared"
    assert manager.shim_dir == expected_shim, "an unmatched path must not be reset"
    assert created.exists(), "the unused created directory must remain"
    assert shim.exists(), "the unmatched shim directory must remain"
    assert not caplog.records, "an unmatched path must not warn"


def test_cleanup_removes_a_directory_reached_through_an_equivalent_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Normalization-equivalent paths still identify the created directory."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    created = tmp_path / "ShimDir"
    created.mkdir()
    manager = EnvironmentManager()
    manager._created_dir = Path(str(created).lower())
    manager.shim_dir = created
    cleanup_errors: list[CleanupError] = []

    manager._cleanup_temporary_directory(cleanup_errors)

    assert cleanup_errors == [], "cleanup must record no errors"
    assert not created.exists(), "an equivalent path must still be removed"
    assert manager._created_dir is None, "the created directory must be cleared"


def test_exit_reports_restoration_then_removal_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both cleanup failures are reported in order with the first as cause."""
    original_env = os.environ.copy()
    expected_message = (
        "Cleanup failed: Environment restoration failed: restore failed; "
        "Directory cleanup failed: rmtree failed"
    )
    manager = EnvironmentManager()
    created: Path | None = None

    with (
        mock.patch(
            "cmd_mox.environment._restore_env",
            side_effect=OSError("restore failed"),
        ),
        mock.patch(
            "cmd_mox.environment.robust_rmtree",
            side_effect=OSError("rmtree failed"),
        ),
        caplog.at_level(logging.ERROR),
    ):
        try:
            with pytest.raises(RuntimeError) as excinfo, manager:
                created = manager.shim_dir
        finally:
            # Restore directly: the test must not rely on the production
            # helper whose failure it is exercising.
            os.environ.clear()
            os.environ.update(original_env)
            if created is not None:
                shutil.rmtree(created, ignore_errors=True)

    assert str(excinfo.value) == expected_message, (
        "both cleanup failures must appear in order"
    )
    assert isinstance(excinfo.value.__cause__, OSError), (
        "the first cleanup failure must be the cause"
    )
    assert str(excinfo.value.__cause__) == "restore failed", (
        "the restoration failure must be the cause"
    )
    logged = [
        record.message for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert logged == [
        (
            "EnvironmentManager cleanup encountered errors: "
            "Environment restoration failed: restore failed; "
            "Directory cleanup failed: rmtree failed"
        )
    ], "the aggregate failure must be logged once"
    assert os.environ == original_env, "the test must restore the environment"


def test_exit_logs_no_error_for_a_clean_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clean exit reports nothing at ERROR level."""
    with caplog.at_level(logging.ERROR), EnvironmentManager():
        pass

    assert not [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ], "a clean exit must not log an error"


def test_body_exception_propagates_without_an_error_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing body stays primary and clean cleanup logs nothing."""
    message = "body boom"

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(ValueError, match=r"^body boom$"),
        EnvironmentManager(),
    ):
        raise ValueError(message)

    assert not [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ], "cleanup must not log over a body exception"


def test_unexpected_restore_error_releases_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-OS restoration error must not strand the directory or active slot."""
    from cmd_mox import environment

    restore = environment._restore_env

    def fail_after_restore(original: dict[str, str]) -> None:
        """Simulate a failure after restoring the test process environment."""
        restore(original)
        msg = "restore interrupted"
        raise RuntimeError(msg)

    monkeypatch.setattr(environment, "_restore_env", fail_after_restore)
    manager = EnvironmentManager()
    manager.__enter__()
    directory = manager.shim_dir
    assert directory is not None
    with pytest.raises(RuntimeError, match="restore interrupted"):
        manager.__exit__(None, None, None)
    assert EnvironmentManager.get_active_manager() is None
    assert not directory.exists()
