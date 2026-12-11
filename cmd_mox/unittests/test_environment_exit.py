"""Exit cleanup tests for :class:`EnvironmentManager`."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from unittest import mock

import pytest

import cmd_mox.environment as envmod
from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import CleanupError, EnvironmentManager


def test_exit_clears_the_active_marker_and_timeout() -> None:
    """Exit clears thread-local state and any stored timeout override."""
    manager = EnvironmentManager()

    with manager:
        manager.export_ipc_environment(timeout=3.0)
        assert manager.ipc_timeout is not None
        assert math.isclose(manager.ipc_timeout, 3.0)

    assert manager.ipc_timeout is None
    assert EnvironmentManager.get_active_manager() is None
    assert manager._orig_env is None


def test_cleanup_skips_when_only_the_created_directory_is_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A missing shim path is not treated as a mismatched replacement."""
    manager = EnvironmentManager()
    created = tmp_path / "created"
    created.mkdir()
    manager._created_dir = created
    manager.shim_dir = None
    cleanup_errors: list[CleanupError] = []

    with caplog.at_level(logging.WARNING):
        manager._cleanup_temporary_directory(cleanup_errors)

    assert cleanup_errors == []
    assert manager._created_dir is None
    assert created.exists()
    assert not caplog.records


def test_cleanup_skips_when_only_the_shim_directory_is_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A shim path without a created directory is left in place."""
    manager = EnvironmentManager()
    shim = tmp_path / "shim"
    shim.mkdir()
    manager._created_dir = None
    manager.shim_dir = shim
    cleanup_errors: list[CleanupError] = []

    with caplog.at_level(logging.WARNING):
        manager._cleanup_temporary_directory(cleanup_errors)

    assert cleanup_errors == []
    assert manager._created_dir is None
    assert manager.shim_dir == shim
    assert shim.exists()
    assert not caplog.records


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

    assert cleanup_errors == []
    assert not created.exists()
    assert manager._created_dir is None


def test_exit_reports_restoration_then_removal_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both cleanup failures are reported in order with the first as cause."""
    original_env = os.environ.copy()
    real_restore = envmod._restore_env
    expected_message = (
        "Cleanup failed: Environment restoration failed: restore failed; "
        "Directory cleanup failed: rmtree failed"
    )
    manager = EnvironmentManager()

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
                pass
        finally:
            real_restore(original_env)

    assert str(excinfo.value) == expected_message
    assert isinstance(excinfo.value.__cause__, OSError)
    assert str(excinfo.value.__cause__) == "restore failed"
    logged = [
        record.message for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert logged == [
        (
            "EnvironmentManager cleanup encountered errors: "
            "Environment restoration failed: restore failed; "
            "Directory cleanup failed: rmtree failed"
        )
    ]
    assert os.environ == original_env


def test_exit_logs_no_error_for_a_clean_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clean exit reports nothing at ERROR level."""
    with caplog.at_level(logging.ERROR), EnvironmentManager():
        pass

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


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

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
