"""Unit tests for :mod:`cmd_mox.environment`."""

from __future__ import annotations

import collections.abc as cabc
import dataclasses as dc
import logging
import math
import os
import stat
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest

import cmd_mox.environment as envmod
from cmd_mox import _path_utils as path_utils
from cmd_mox.environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    CleanupError,
    EnvironmentManager,
    ensure_dir_exists,
    validate_env_attr,
)
from cmd_mox.errors import MissingEnvironmentError
from cmd_mox.fs_retry import RemovalRetryPolicy, RobustRmtreeError, robust_rmtree
from cmd_mox.unittests._env_helpers import (
    require_shim_dir,
    require_socket_path,
)

type CleanupCallable = cabc.Callable[[list[envmod.CleanupError]], None]


def test_environment_manager_modifies_and_restores() -> None:
    """Path and env variables should be modified and later restored."""
    original_env = os.environ.copy()
    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        assert env.shim_dir.exists()
        assert os.environ["PATH"].split(os.pathsep)[0] == str(env.shim_dir)
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(env.socket_path)
        os.environ["EXTRA_VAR"] = "temp"
    assert os.environ == original_env
    assert env.shim_dir is not None
    assert not env.shim_dir.exists()


def test_environment_manager_uses_unique_resources() -> None:
    """Each EnvironmentManager instance should use its own directory and socket."""
    with EnvironmentManager() as first:
        first_dir = require_shim_dir(first)
        first_socket = require_socket_path(first)
        assert first_socket.parent == first_dir

    with EnvironmentManager() as second:
        second_dir = require_shim_dir(second)
        second_socket = require_socket_path(second)
        assert second_socket.parent == second_dir

    assert first_dir != second_dir
    assert first_socket != second_socket
    assert not first_dir.exists()
    assert not second_dir.exists()


def test_ensure_dir_exists_accepts_directory(tmp_path: Path) -> None:
    """Existing directories are returned unchanged."""
    directory = tmp_path / "present"
    directory.mkdir()

    assert ensure_dir_exists(directory, name="Shim directory") == directory


def test_ensure_dir_exists_rejects_missing_dir(tmp_path: Path) -> None:
    """Missing directories raise with a consistent error message."""
    missing = tmp_path / "absent"

    msg = "Shim directory does not exist"
    with pytest.raises(FileNotFoundError, match=msg):
        ensure_dir_exists(missing, name="Shim directory")


def test_ensure_dir_exists_rejects_non_directory(tmp_path: Path) -> None:
    """Non-directory paths surface a clear error."""
    file_path = tmp_path / "not_a_dir"
    file_path.write_text("content")

    msg = "Shim directory is not a directory"
    with pytest.raises(FileNotFoundError, match=msg):
        ensure_dir_exists(file_path, name="Shim directory")


def test_ensure_dir_exists_supports_custom_error_type() -> None:
    """Custom error types allow consistent domain exceptions."""
    msg = "Replay shim directory is missing"
    with pytest.raises(MissingEnvironmentError, match=msg):
        ensure_dir_exists(
            None,
            name="Replay shim directory",
            error_type=MissingEnvironmentError,
        )


def test_ensure_dir_exists_uses_missing_message_override() -> None:
    """Custom missing_message overrides the default error text."""
    msg = "custom message"
    with pytest.raises(MissingEnvironmentError, match=msg):
        ensure_dir_exists(
            None,
            name="Replay shim directory",
            error_type=MissingEnvironmentError,
            missing_message=msg,
        )


def test_ensure_dir_exists_accepts_str_path(tmp_path: Path) -> None:
    """String paths are accepted and resolved correctly."""
    directory = tmp_path / "present_str"
    directory.mkdir()

    result = ensure_dir_exists(str(directory), name="Shim directory")
    assert result == directory


def test_export_ipc_environment_sets_timeout() -> None:
    """export_ipc_environment exposes timeout overrides when provided."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=2.5)
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "2.5"
        assert env.ipc_timeout is not None
        assert math.isclose(env.ipc_timeout, 2.5)


@pytest.mark.parametrize("invalid", [0, -1, -0.1, float("nan"), float("inf")])
def test_export_ipc_environment_rejects_invalid_timeout(invalid: float) -> None:
    """Invalid timeout overrides should raise ValueError."""
    with EnvironmentManager() as env:
        msg = "timeout must be > 0 and finite"
        with pytest.raises(ValueError, match=msg):
            env.export_ipc_environment(timeout=invalid)


@pytest.mark.parametrize(
    "invalid_type",
    [None, True, [], {}, "five", complex(1, 1)],
)
def test_export_ipc_environment_invalid_timeout_type(invalid_type: object) -> None:
    """Invalid timeout types should propagate TypeError."""
    with EnvironmentManager() as env, pytest.raises(TypeError):
        env.export_ipc_environment(timeout=invalid_type)


def test_export_ipc_environment_reuses_previous_timeout() -> None:
    """Subsequent exports reuse the last valid timeout override."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=3.25)
        env.export_ipc_environment()
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "3.25"
        assert env.ipc_timeout is not None
        assert math.isclose(env.ipc_timeout, 3.25)


def test_export_ipc_environment_clears_missing_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """export_ipc_environment removes stale timeout variables."""
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, "9.0")

    with EnvironmentManager() as env:
        # __enter__ calls export_ipc_environment() without a timeout override.
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ
        assert env.ipc_timeout is None


def test_export_ipc_environment_rejects_inactive_manager() -> None:
    """Calling export_ipc_environment before entering raises the exact error."""
    mgr = EnvironmentManager()
    with pytest.raises(
        RuntimeError,
        match=r"^Cannot export IPC settings before entering the environment$",
    ):
        mgr.export_ipc_environment(timeout=1.0)


def test_environment_restores_modified_vars() -> None:
    """User-modified variables inside context should revert on exit."""
    os.environ["TEST_VAR"] = "before"
    with EnvironmentManager():
        os.environ["TEST_VAR"] = "inside"
    assert os.environ["TEST_VAR"] == "before"
    del os.environ["TEST_VAR"]


def test_environment_manager_restores_on_exception() -> None:
    """Environment is restored even if the context body raises."""
    original_env = os.environ.copy()
    holder: dict[str, Path | None] = {"path": None}

    def trigger_error() -> None:
        """Enter the manager and raise so the restore path runs."""
        with EnvironmentManager() as env:
            holder["path"] = env.shim_dir
            assert env.shim_dir is not None
            assert env.shim_dir.exists()
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        trigger_error()
    assert os.environ == original_env
    assert holder["path"] is not None
    assert not holder["path"].exists()


def test_environment_manager_nested_raises() -> None:
    """Nesting EnvironmentManager should raise RuntimeError."""
    original_env = os.environ.copy()
    outer = EnvironmentManager()
    with outer as env:
        with pytest.raises(RuntimeError):
            EnvironmentManager().__enter__()
        assert os.environ["PATH"].split(os.pathsep)[0] == str(env.shim_dir)
    assert os.environ == original_env


def test_environment_restores_deleted_vars() -> None:
    """Deletion of variables inside context is undone on exit."""
    os.environ["DEL_VAR"] = "before"
    with EnvironmentManager():
        del os.environ["DEL_VAR"]
    assert os.environ["DEL_VAR"] == "before"
    del os.environ["DEL_VAR"]


def test_robust_rmtree_success(tmp_path: Path) -> None:
    """Test that robust_rmtree successfully removes a directory."""
    test_dir = tmp_path / "test_remove"
    test_dir.mkdir()
    (test_dir / "file.txt").write_text("test")

    assert test_dir.exists()
    robust_rmtree(test_dir)
    assert not test_dir.exists()


def test_robust_rmtree_nonexistent_path(tmp_path: Path) -> None:
    """Test that robust_rmtree handles nonexistent paths gracefully."""
    nonexistent = tmp_path / "does_not_exist"
    assert not nonexistent.exists()
    robust_rmtree(nonexistent)  # Should not raise


def test_robust_rmtree_retry_on_failure(tmp_path: Path) -> None:
    """Test that robust_rmtree retries on failure."""
    test_dir = tmp_path / "test_retry"
    test_dir.mkdir()

    with mock.patch("cmd_mox.fs_retry.shutil.rmtree") as mock_rmtree:
        # Simulate transient failure followed by success
        mock_rmtree.side_effect = [OSError("Permission denied"), None]

        robust_rmtree(
            test_dir, config=RemovalRetryPolicy(max_attempts=3, retry_delay=0.01)
        )

        assert mock_rmtree.call_count == 2


def test_robust_rmtree_max_attempts_exceeded(tmp_path: Path) -> None:
    """Test that robust_rmtree raises after max attempts exceeded."""
    test_dir = tmp_path / "test_fail"
    test_dir.mkdir()

    with mock.patch("cmd_mox.fs_retry.shutil.rmtree") as mock_rmtree:
        mock_rmtree.side_effect = OSError("Persistent permission denied")

        with pytest.raises(RobustRmtreeError) as exc:
            robust_rmtree(
                test_dir, config=RemovalRetryPolicy(max_attempts=2, retry_delay=0.01)
            )

        assert mock_rmtree.call_count == 2  # Initial + 1 retry
    assert isinstance(exc.value.__cause__, OSError)


def test_environment_manager_robust_cleanup_success() -> None:
    """Test EnvironmentManager uses robust cleanup successfully."""
    original_env = os.environ.copy()

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        test_file = env.shim_dir / "test.txt"
        test_file.write_text("test content")
        assert test_file.exists()

    assert os.environ == original_env
    assert env.shim_dir is not None
    assert not env.shim_dir.exists()


def test_environment_manager_cleanup_error_basic() -> None:
    """Ensure EnvironmentManager handles generic cleanup errors."""
    original_env = os.environ.copy()

    with mock.patch("cmd_mox.environment.robust_rmtree") as mock_rmtree:
        mock_rmtree.side_effect = OSError("Cleanup failed")

        with (
            pytest.raises(RuntimeError, match="Cleanup failed"),
            EnvironmentManager(),
        ):
            pass

    # Environment should still be restored despite cleanup failure
    assert os.environ == original_env


def test_environment_manager_cleanup_robust_error() -> None:
    """Cleanup should surface RobustRmtreeError via RuntimeError wrapper."""
    original_env = os.environ.copy()
    failure = RobustRmtreeError(Path("shim"), 3, OSError("locked"))

    with mock.patch("cmd_mox.environment.robust_rmtree") as mock_rmtree:
        mock_rmtree.side_effect = failure

        with (
            pytest.raises(RuntimeError, match="Cleanup failed"),
            EnvironmentManager(),
        ):
            pass

    assert os.environ == original_env


def test_environment_manager_cleanup_error_during_exception() -> None:
    """Test cleanup errors are logged but don't mask original exceptions.

    Raises
    ------
    ValueError
        The original exception raised while the environment is active.
    """
    original_env = os.environ.copy()

    with mock.patch("cmd_mox.environment.robust_rmtree") as mock_rmtree:
        mock_rmtree.side_effect = OSError("Cleanup failed")

        # Original exception should be preserved, cleanup error logged
        msg = "original error"
        with (
            pytest.raises(ValueError, match="original error"),
            EnvironmentManager(),
        ):
            raise ValueError(msg)

    assert os.environ == original_env


@dc.dataclass(frozen=True)
class CleanupErrorTestConfig:
    """Configuration for cleanup error test scenarios."""

    check_cause: bool = False
    manual_restore: bool = False


@dc.dataclass(frozen=True)
class CleanupErrorTestCase:
    """Test parameters for cleanup error scenarios."""

    mock_target: str
    error_message: str
    expected_error_pattern: str
    config: CleanupErrorTestConfig


def _test_environment_cleanup_error(
    test_case: CleanupErrorTestCase,
) -> None:
    """Validate cleanup error handling and state restoration."""
    original_env = os.environ.copy()

    with mock.patch(test_case.mock_target) as mock_method:
        mock_method.side_effect = OSError(test_case.error_message)
        mgr = EnvironmentManager()
        with (
            pytest.raises(
                RuntimeError, match=test_case.expected_error_pattern
            ) as excinfo,
            mgr,
        ):
            pass
        assert envmod.EnvironmentManager.get_active_manager() is None
        if test_case.config.check_cause:
            assert isinstance(excinfo.value.__cause__, OSError)
            assert str(excinfo.value.__cause__) == test_case.error_message

    if test_case.config.manual_restore:
        envmod._restore_env(original_env)

    assert os.environ == original_env


@pytest.mark.parametrize(
    "test_case",
    [
        CleanupErrorTestCase(
            "cmd_mox.environment._restore_env",
            "restore failed",
            "Cleanup failed: Environment restoration failed: restore failed",
            CleanupErrorTestConfig(manual_restore=True),
        ),
        CleanupErrorTestCase(
            "cmd_mox.environment.robust_rmtree",
            "rmtree failed",
            "Cleanup failed: Directory cleanup failed: rmtree failed",
            CleanupErrorTestConfig(check_cause=True),
        ),
    ],
)
def test_environment_manager_cleanup_error_handling(
    test_case: CleanupErrorTestCase,
) -> None:
    """Validate cleanup errors raise RuntimeError and reset state."""
    _test_environment_cleanup_error(test_case)


@dc.dataclass(frozen=True, slots=True)
class CleanupScenario:
    """Describe a temporary-directory cleanup scenario."""

    name: str
    should_remove: bool


def _prepare_cleanup_scenario(
    scenario: CleanupScenario, tmp_path: Path, mgr: EnvironmentManager
) -> tuple[Path | None, Path | None]:
    """Configure *mgr* to emulate *scenario* and return relevant paths.

    Returns
    -------
    tuple[pathlib.Path | None, pathlib.Path | None]
        The created directory and any replacement directory.

    Raises
    ------
    AssertionError
        If *scenario* names an unsupported cleanup case.
    """
    match scenario.name:
        case "uninitialized":
            mgr._created_dir = None
            mgr.shim_dir = None
            return None, None
        case "missing":
            created = tmp_path / "missing"
            created.mkdir()
            mgr._created_dir = created
            mgr.shim_dir = created
            created.rmdir()
            return created, None
        case "replaced":
            created = tmp_path / "original"
            replacement = tmp_path / "replacement"
            created.mkdir()
            replacement.mkdir()
            mgr._created_dir = created
            mgr.shim_dir = replacement
            return created, replacement
        case "present":
            created = tmp_path / "dir"
            created.mkdir()
            mgr._created_dir = created
            mgr.shim_dir = created
            return created, None
        case _:
            msg = f"Unknown scenario: {scenario.name}"
            raise AssertionError(msg)


@pytest.mark.parametrize(
    "scenario",
    [
        CleanupScenario("uninitialized", should_remove=False),
        CleanupScenario("missing", should_remove=False),
        CleanupScenario("replaced", should_remove=False),
        CleanupScenario("present", should_remove=True),
    ],
    ids=lambda scenario: scenario.name,
)
def test_cleanup_temporary_directory_skip_logic(
    tmp_path: Path,
    scenario: CleanupScenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify cleanup skips or removes directories for each scenario.

    Raises
    ------
    AssertionError
        If the parameterized scenario name is unsupported.
    """
    mgr = EnvironmentManager()
    created, replacement = _prepare_cleanup_scenario(scenario, tmp_path, mgr)

    cleanup_errors: list[CleanupError] = []
    caplog.clear()

    real_rmtree = envmod.robust_rmtree
    with mock.patch("cmd_mox.environment.robust_rmtree") as rm:
        rm.side_effect = real_rmtree

        if scenario.name == "replaced":
            with caplog.at_level(logging.WARNING):
                EnvironmentManager._cleanup_temporary_directory(mgr, cleanup_errors)
        else:
            EnvironmentManager._cleanup_temporary_directory(mgr, cleanup_errors)

        assert cleanup_errors == []
        assert mgr._created_dir is None

        if scenario.should_remove:
            assert created is not None
            rm.assert_called_once_with(created, logger=envmod.logger)
        else:
            rm.assert_not_called()

        match scenario.name:
            case "present":
                assert created is not None
                # A matching shim directory should be removed by cleanup.
                assert not created.exists()
            case "missing":
                assert created is not None
                assert not created.exists()
            case "replaced":
                assert created is not None
                assert created.exists()
                assert replacement is not None
                assert replacement.exists()
                assert mgr.shim_dir is None
                assert any(
                    record.levelno == logging.WARNING
                    and record.message.startswith(
                        "Skipping cleanup for original temporary directory"
                    )
                    for record in caplog.records
                ), caplog.text
            case "uninitialized":
                assert created is None
                assert replacement is None
                assert mgr.shim_dir is None
            case _:
                msg = f"Unhandled scenario: {scenario.name}"
                raise AssertionError(msg)


def test_environment_manager_readonly_file_cleanup(tmp_path: Path) -> None:
    """Test that cleanup handles read-only files appropriately."""
    # This test primarily checks the Windows-specific path but runs on all platforms
    test_dir = tmp_path / "readonly_test"
    test_dir.mkdir()
    readonly_file = test_dir / "readonly.txt"
    readonly_file.write_text("readonly content")

    # Make file read-only
    readonly_file.chmod(stat.S_IREAD)

    # The robust cleanup should handle this
    robust_rmtree(test_dir)
    assert not test_dir.exists()


def test_active_manager_is_thread_local() -> None:
    """Each thread should track its own active EnvironmentManager."""
    results: list[EnvironmentManager | None] = []

    def check_manager() -> None:
        """Record the active manager as seen from a fresh thread."""
        results.append(EnvironmentManager.get_active_manager())

    with EnvironmentManager():
        thread = threading.Thread(target=check_manager)
        thread.start()
        thread.join()

    assert results == [None]


def test_maybe_shorten_windows_path_prefers_short_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long Windows paths should prefer the filesystem-provided short alias."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    captured: list[Path] = []

    def fake_get_short_path(path: Path) -> Path:
        """Record the requested path and return a fixed short alias."""
        captured.append(path)
        return Path("C:/SHORT~1")

    monkeypatch.setattr(envmod, "_get_short_path", fake_get_short_path)
    original = Path("C:/long-directory-name")
    result = envmod._maybe_shorten_windows_path(original)
    assert result == Path("C:/SHORT~1")
    assert captured == [original]


def test_maybe_shorten_windows_path_returns_original_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the filesystem declines to provide a short path the input is reused."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    monkeypatch.setattr(envmod, "_get_short_path", lambda _path: None)
    original = Path("C:/still-long")
    result = envmod._maybe_shorten_windows_path(original)
    assert result == original


def test_maybe_shorten_windows_path_skips_short_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short directories should avoid the Windows API call entirely."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    called = False

    def fake_get_short_path(path: Path) -> Path:
        """Record that the Windows API was called and echo the path back."""
        nonlocal called
        called = True
        return path

    monkeypatch.setattr(envmod, "_get_short_path", fake_get_short_path)
    original = Path("C:/short")
    assert envmod._maybe_shorten_windows_path(original) == original
    assert not called


def test_path_identity_normalizes_case_and_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Path identity should normalize separators and casing on Windows."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    upper = Path(r"C:\Tools\..\BIN")
    lower = Path(r"c:\bin")

    assert envmod._path_identity(upper) == envmod._path_identity(lower)


def test_path_identity_handles_none() -> None:
    """Unset paths should preserve a ``None`` identity."""
    assert envmod._path_identity(None) is None


def test_should_shorten_path_respects_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only Windows paths exceeding the threshold should trigger shortening."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", False)
    assert envmod._should_shorten_path(tmp_path / "short") is False

    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 20)
    assert envmod._should_shorten_path(Path("short")) is False
    boundary_path = Path("x" * envmod._MAX_PATH_THRESHOLD)
    assert envmod._should_shorten_path(boundary_path) is True
    assert envmod._should_shorten_path(Path("x" * 25)) is True


def test_path_identity_guides_directory_comparisons(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Case-insensitive comparisons should treat matching paths as equal."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    shim_dir = tmp_path / "ShimDir"
    shim_dir.mkdir()

    manager = envmod.EnvironmentManager()
    manager.shim_dir = shim_dir
    manager._created_dir = Path(str(shim_dir).lower())

    assert manager._should_skip_directory_removal() is False
    assert manager._has_mismatched_directories() is False


def test_new_manager_starts_inactive_with_default_prefix() -> None:
    """A fresh manager owns no paths, timeout, or environment snapshot."""
    manager = EnvironmentManager()

    assert manager.shim_dir is None
    assert manager.socket_path is None
    assert manager.ipc_timeout is None
    assert manager._created_dir is None
    assert manager._orig_env is None
    assert manager._prefix == "cmdmox-"
    assert manager.original_environment == {}
    assert EnvironmentManager.get_active_manager() is None


def test_custom_prefix_names_the_temporary_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The constructor prefix is the one the temporary directory uses."""
    # A shortened 8.3 alias does not retain the prefix, so this test keeps the
    # real temporary name by raising the shortening threshold out of reach.
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)

    with EnvironmentManager(prefix="custom-prefix-") as env:
        assert env._prefix == "custom-prefix-"
        assert env.shim_dir is not None
        assert env.shim_dir.name.startswith("custom-prefix-")


def test_enter_returns_self_and_records_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry yields the manager itself and snapshots the live environment."""
    monkeypatch.setenv("CMOX_SNAPSHOT_SENTINEL", "before")
    manager = EnvironmentManager()

    with manager as entered:
        assert entered is manager
        assert EnvironmentManager.get_active_manager() is manager
        assert manager.original_environment["CMOX_SNAPSHOT_SENTINEL"] == "before"
        assert manager._created_dir == manager.shim_dir
        assert manager.shim_dir is not None
        assert manager.shim_dir.exists()

    assert EnvironmentManager.get_active_manager() is None
    assert manager._orig_env is None
    assert os.environ["CMOX_SNAPSHOT_SENTINEL"] == "before"


def test_enter_rejects_reentry_of_the_same_instance() -> None:
    """Re-entering an active manager reports the nesting prohibition."""
    with (
        EnvironmentManager() as manager,
        pytest.raises(RuntimeError, match=r"^EnvironmentManager cannot be nested$"),
    ):
        manager.__enter__()


def test_enter_rejects_a_second_manager_in_the_same_thread() -> None:
    """A second manager cannot activate while another is active."""
    other = EnvironmentManager()

    with EnvironmentManager():
        with pytest.raises(
            RuntimeError, match=r"^EnvironmentManager cannot be nested$"
        ):
            other.__enter__()
        assert other._orig_env is None
        assert other.shim_dir is None
        assert other.socket_path is None


def test_enter_prepends_the_shim_directory_to_existing_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim directory is the first PATH entry, followed by the original."""
    original_path = os.pathsep.join(["/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", original_path)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        assert os.environ["PATH"] == os.pathsep.join([
            str(env.shim_dir),
            original_path,
        ])


def test_enter_builds_path_without_an_original_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent PATH becomes the shim directory plus a trailing separator."""
    monkeypatch.delenv("PATH", raising=False)

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        assert os.environ["PATH"] == str(env.shim_dir) + os.pathsep

    assert "PATH" not in os.environ


def test_enter_exports_socket_and_clears_stale_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry exports the socket and removes an inherited timeout variable."""
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, "9.0")
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, "stale")

    with EnvironmentManager() as env:
        assert env.shim_dir is not None
        expected_socket = env.shim_dir / "ipc.sock"
        assert env.socket_path == expected_socket
        assert os.environ[CMOX_IPC_SOCKET_ENV] == str(expected_socket)
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ

    assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "9.0"
    assert os.environ[CMOX_IPC_SOCKET_ENV] == "stale"


def test_enter_sets_and_restores_pathext_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A simulated Windows entry adds ``.CMD`` and restores the snapshot."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    monkeypatch.setenv("PATHEXT", ".COM")
    expected = os.pathsep.join([".COM", ".CMD"])

    with EnvironmentManager():
        assert os.environ["PATHEXT"] == expected

    assert os.environ["PATHEXT"] == ".COM"


def test_enter_defaults_pathext_on_windows_and_restores_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``PATHEXT`` receives the default list, then disappears."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 10_000)
    monkeypatch.delenv("PATHEXT", raising=False)
    expected = os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"])

    with EnvironmentManager():
        assert os.environ["PATHEXT"] == expected

    assert "PATHEXT" not in os.environ


def test_enter_uses_and_removes_a_shortened_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The manager adopts the shortened alias and removes it on exit."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    temporary = tmp_path / "unshortened"
    temporary.mkdir()
    short_alias = tmp_path / "SHORT~1"
    short_alias.mkdir()

    def fake_mkdtemp(*, prefix: str) -> str:
        """Return the unshortened directory the manager asked for."""
        assert prefix == "cmdmox-"
        return str(temporary)

    monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(envmod, "_get_short_path", lambda _path: short_alias)

    with EnvironmentManager() as env:
        assert env.shim_dir == short_alias
        assert env._created_dir == short_alias

    assert not short_alias.exists()
    temporary.rmdir()


def test_manager_can_be_reused_after_exit() -> None:
    """An exited manager is inactive and may enter again."""
    manager = EnvironmentManager()

    with manager as first:
        first_dir = require_shim_dir(first)

    with manager as second:
        second_dir = require_shim_dir(second)
        assert second is manager
        assert second_dir != first_dir
        assert second_dir.exists()

    assert not second_dir.exists()
    assert EnvironmentManager.get_active_manager() is None


def test_validate_env_attr_accepts_an_existing_directory(tmp_path: Path) -> None:
    """A directory-valued attribute validates without a message."""
    manager = EnvironmentManager()
    manager.shim_dir = tmp_path

    assert validate_env_attr(manager, "shim_dir") is None


def test_validate_env_attr_reports_a_missing_directory() -> None:
    """An unset shim directory names the user-facing label."""
    manager = EnvironmentManager()
    manager.shim_dir = None

    assert validate_env_attr(manager, "shim_dir") == (
        "Replay shim directory is missing"
    )


def test_validate_env_attr_reports_a_nonexistent_directory(
    tmp_path: Path,
) -> None:
    """A path that does not exist carries the path in the message."""
    manager = EnvironmentManager()
    manager.shim_dir = tmp_path / "absent"

    assert validate_env_attr(manager, "shim_dir") == (
        f"Replay shim directory does not exist: {manager.shim_dir}"
    )


def test_validate_env_attr_reports_a_non_directory(tmp_path: Path) -> None:
    """A regular file is rejected as a shim directory."""
    file_path = tmp_path / "file"
    file_path.write_text("content")
    manager = EnvironmentManager()
    manager.shim_dir = file_path

    assert validate_env_attr(manager, "shim_dir") == (
        f"Replay shim directory is not a directory: {file_path}"
    )


def test_validate_env_attr_reports_a_missing_socket(tmp_path: Path) -> None:
    """A socket path only has to be set, not to exist."""
    manager = EnvironmentManager()
    manager.socket_path = None

    assert validate_env_attr(manager, "socket_path") == (
        "Replay socket path is missing"
    )

    manager.socket_path = tmp_path / "does-not-exist.sock"
    assert validate_env_attr(manager, "socket_path") is None


class _ManagerWithExtraAttribute(EnvironmentManager):
    """Manager exposing one attribute outside the validation rules."""

    extra_attr: str | None = None


def test_validate_env_attr_formats_an_unknown_attribute(
    tmp_path: Path,
) -> None:
    """An unknown attribute gets a spaced label and a missing-value error."""
    assert validate_env_attr(EnvironmentManager(), "mystery_attr") == (
        "Replay mystery attr is missing"
    )

    manager = _ManagerWithExtraAttribute()
    manager.extra_attr = str(tmp_path / "absent" / "value")
    assert validate_env_attr(manager, "extra_attr") is None


def test_export_removes_an_inherited_timeout_when_none_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exporting with no stored override leaves the timeout variable absent."""
    monkeypatch.delenv(CMOX_IPC_TIMEOUT_ENV, raising=False)

    with EnvironmentManager() as env:
        env.export_ipc_environment()
        assert CMOX_IPC_TIMEOUT_ENV not in os.environ
        assert env.ipc_timeout is None


def test_export_replaces_a_stored_override() -> None:
    """A second explicit export replaces both the value and the variable."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=2.5)
        env.export_ipc_environment(timeout=4.0)

        assert env.ipc_timeout is not None
        assert math.isclose(env.ipc_timeout, 4.0)
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "4.0"


def test_export_renders_an_integer_timeout_as_text() -> None:
    """Integer overrides are stored and exported in their shortest form."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=3)

        assert env.ipc_timeout == 3
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "3"


def test_invalid_override_leaves_the_stored_timeout_unchanged() -> None:
    """A rejected override does not disturb a previously valid one."""
    with EnvironmentManager() as env:
        env.export_ipc_environment(timeout=2.5)

        with pytest.raises(ValueError, match=r"^timeout must be > 0 and finite$"):
            env.export_ipc_environment(timeout=0)

        assert env.ipc_timeout is not None
        assert math.isclose(env.ipc_timeout, 2.5)
        assert os.environ[CMOX_IPC_TIMEOUT_ENV] == "2.5"


@pytest.mark.parametrize("invalid", [None, True])
def test_export_rejects_non_numeric_overrides_exactly(
    invalid: object,
) -> None:
    """``None`` and booleans are rejected with the real-number message."""
    with (
        EnvironmentManager() as env,
        pytest.raises(TypeError, match=r"^timeout must be a real number$"),
    ):
        env.export_ipc_environment(timeout=invalid)


def test_export_rejects_negative_infinity_exactly() -> None:
    """Negative infinity is numeric but fails the positive-finite bound."""
    with (
        EnvironmentManager() as env,
        pytest.raises(ValueError, match=r"^timeout must be > 0 and finite$"),
    ):
        env.export_ipc_environment(timeout=float("-inf"))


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
