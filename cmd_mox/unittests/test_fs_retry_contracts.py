"""Behavioural contracts for the filesystem retry helpers.

These tests pin what callers and operators can observe: the records the
module's loggers emit, the delays it sleeps for, the exceptions it raises and
the filesystem state it leaves behind. They complement the narrower unit tests
in ``test_fs_retry.py`` without spying on private helpers.
"""

from __future__ import annotations

import logging
import os
import stat
import typing as typ
from pathlib import Path

import pytest

from cmd_mox import fs_retry

if typ.TYPE_CHECKING:
    import collections.abc as cabc

MODULE_LOGGER_NAME = "cmd_mox.fs_retry"
TEST_LOGGER_NAME = "cmd_mox.unittests.fs_retry"


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record retry delays instead of sleeping through them."""
    recorded: list[float] = []
    monkeypatch.setattr(fs_retry.time, "sleep", recorded.append)
    return recorded


class LoggingHarness(typ.NamedTuple):
    """Captured retry records and sleep calls for one test."""

    caplog: pytest.LogCaptureFixture
    logger: logging.Logger
    sleeps: list[float]

    def messages(self) -> list[str]:
        """Return the records rendered for the harness logger."""
        return _messages(self.caplog, self.logger.name)

    def records(self) -> list[logging.LogRecord]:
        """Return the captured records emitted by the harness logger."""
        return _records(self.caplog, self.logger.name)


@pytest.fixture
def harness(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> LoggingHarness:
    """Capture retry log records and sleep calls for one test."""
    sleeps: list[float] = []
    monkeypatch.setattr(fs_retry.time, "sleep", sleeps.append)
    caplog.set_level(logging.DEBUG, logger=TEST_LOGGER_NAME)
    return LoggingHarness(
        caplog=caplog,
        logger=logging.getLogger(TEST_LOGGER_NAME),
        sleeps=sleeps,
    )


@pytest.fixture
def scripted_rmtree(
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]]:
    """Replace ``shutil.rmtree`` with a scripted sequence of outcomes.

    The last outcome repeats once the script is exhausted, and ``None``
    delegates to the real removal so a test can finish successfully.

    Returns
    -------
    collections.abc.Callable[[collections.abc.Sequence[OSError | None]], list[Path]]
        Installer that applies a script and returns the recorded call paths.
    """
    real_rmtree = fs_retry.shutil.rmtree

    def install(outcomes: cabc.Sequence[OSError | None]) -> list[Path]:
        """Patch the sandbox for one script and return its call log."""
        calls: list[Path] = []

        def fake_rmtree(
            path: Path, *, onexc: cabc.Callable[..., None] | None = None
        ) -> None:
            """Raise the scripted outcome or delegate to the real removal."""
            calls.append(path)
            outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
            if outcome is not None:
                raise outcome
            real_rmtree(path)

        monkeypatch.setattr(fs_retry.shutil, "rmtree", fake_rmtree)
        return calls

    return install


def _records(
    caplog: pytest.LogCaptureFixture, logger_name: str
) -> list[logging.LogRecord]:
    """Return the captured records emitted by *logger_name*."""
    return [record for record in caplog.records if record.name == logger_name]


def _messages(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[str]:
    """Return the rendered messages emitted by *logger_name*."""
    return [record.getMessage() for record in _records(caplog, logger_name)]


def test_retry_unlink_logs_each_failed_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: LoggingHarness,
) -> None:
    """Each failure logs its attempt number and the configured delay."""
    target = tmp_path / "locked.txt"
    target.write_text("locked", encoding="utf-8")
    failures = [PermissionError("first"), PermissionError("second")]
    real_unlink = Path.unlink
    calls: list[int] = []

    def flaky_unlink(self: Path) -> None:
        """Fail twice, then remove the target for real."""
        calls.append(1)
        if self == target and len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        real_unlink(self)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    fs_retry.retry_unlink(
        target,
        config=fs_retry.RemovalRetryPolicy(max_attempts=3, retry_delay=0.5),
        logger=harness.logger,
    )

    assert harness.messages() == [
        f"Attempt 1 to remove {target} failed. Retrying in 0.5s...",
        f"Attempt 2 to remove {target} failed. Retrying in 0.5s...",
    ], "the retry records should name every failed attempt and its delay"
    assert [record.levelno for record in harness.records()] == [
        logging.DEBUG,
        logging.DEBUG,
    ], "retry records belong at DEBUG level"
    assert harness.sleeps == [0.5, 0.5], (
        "each retry should sleep for the configured delay"
    )


def test_robust_rmtree_logs_retry_then_success(
    tmp_path: Path,
    scripted_rmtree: cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]],
    harness: LoggingHarness,
) -> None:
    """A recovered removal logs the retry and then the success."""
    target = tmp_path / "tree"
    target.mkdir()
    scripted_rmtree([PermissionError("locked"), None])

    fs_retry.robust_rmtree(
        target,
        config=fs_retry.RemovalRetryPolicy(max_attempts=2, retry_delay=0.5),
        logger=harness.logger,
    )

    assert harness.messages() == [
        f"Attempt 1 to remove {target} failed. Retrying in 0.5s...",
        f"Successfully removed temporary directory: {target}",
    ], "the supplied logger should receive both outcome records"
    assert [record.levelno for record in harness.records()] == [
        logging.DEBUG,
        logging.DEBUG,
    ], "both outcome records belong at DEBUG level"
    assert not target.exists(), "the retried removal should succeed"
    assert harness.sleeps == [0.5]


def test_retry_unlink_uses_module_logger_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleeps: list[float],
) -> None:
    """Without a logger argument the module logger receives the records."""
    target = tmp_path / "flaky.txt"
    target.write_text("data", encoding="utf-8")
    real_unlink = Path.unlink
    calls: list[int] = []

    def fail_once(self: Path) -> None:
        """Fail the first unlink, then remove the target for real."""
        calls.append(1)
        if self == target and len(calls) == 1:
            raise PermissionError("locked")
        real_unlink(self)

    monkeypatch.setattr(Path, "unlink", fail_once)

    with caplog.at_level(logging.DEBUG, logger=MODULE_LOGGER_NAME):
        fs_retry.retry_unlink(
            target, config=fs_retry.RemovalRetryPolicy(max_attempts=2, retry_delay=0)
        )

    assert _messages(caplog, MODULE_LOGGER_NAME) == [
        f"Attempt 1 to remove {target} failed. Retrying in 0.0s...",
    ], "the module logger is the default retry sink"
    assert sleeps == [0]


def test_retry_unlink_uses_default_retry_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: list[float],
) -> None:
    """The default unlink policy makes three attempts, sleeping 0.5s apart."""
    target = tmp_path / "stuck.txt"
    target.write_text("locked", encoding="utf-8")
    calls: list[PermissionError] = []

    def locked_unlink(self: Path) -> None:
        """Fail every removal with a fresh error."""
        error = PermissionError("locked")
        calls.append(error)
        raise error

    monkeypatch.setattr(Path, "unlink", locked_unlink)

    with pytest.raises(PermissionError) as raised:
        fs_retry.retry_unlink(target)

    assert len(calls) == 3, "the default policy should allow three attempts"
    assert raised.value is calls[-1], "the final failure should surface unchanged"
    assert sleeps == [0.5, 0.5], "the default delay should be used between attempts"


def test_robust_rmtree_uses_default_retry_policy(
    tmp_path: Path,
    scripted_rmtree: cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]],
    sleeps: list[float],
) -> None:
    """The default rmtree policy makes four attempts, sleeping 0.1s apart."""
    target = tmp_path / "tree"
    target.mkdir()
    calls = scripted_rmtree([PermissionError("locked")])

    with pytest.raises(fs_retry.RobustRmtreeError) as raised:
        fs_retry.robust_rmtree(target)

    assert calls == [target] * 4, "the default policy should allow four attempts"
    assert raised.value.attempts == 4, "the error should report the attempt count"
    assert sleeps == [0.1, 0.1, 0.1], "the default delay should be used between retries"


def test_robust_rmtree_exhaustion_reports_fields_and_cause(
    tmp_path: Path,
    scripted_rmtree: cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]],
    harness: LoggingHarness,
) -> None:
    """Exhaustion logs once and raises an error carrying the final failure."""
    target = tmp_path / "tree"
    target.mkdir()
    failures = [PermissionError(f"attempt {index}") for index in range(1, 4)]
    scripted_rmtree(failures)

    with pytest.raises(fs_retry.RobustRmtreeError) as raised:
        fs_retry.robust_rmtree(
            target,
            config=fs_retry.RemovalRetryPolicy(max_attempts=3, retry_delay=0.5),
            logger=harness.logger,
        )

    error = raised.value
    assert str(error) == f"Failed to remove {target} after 3 attempts"
    assert error.path == target
    assert error.attempts == 3
    assert error.last_exception is failures[-1], "the last failure should be stored"
    assert error.__cause__ is failures[-1], "the last failure should be the cause"
    assert harness.messages() == [
        f"Attempt 1 to remove {target} failed. Retrying in 0.5s...",
        f"Attempt 2 to remove {target} failed. Retrying in 0.5s...",
        f"Failed to remove temporary directory {target} after 3 attempts",
    ], "two retries then a warning should be logged"
    assert harness.records()[-1].levelno == logging.WARNING
    assert harness.sleeps == [0.5, 0.5], "the final attempt must not sleep"


def test_retry_unlink_factory_receives_the_final_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: list[float],
) -> None:
    """A supplied factory wraps the last error and becomes its cause."""
    target = tmp_path / "stuck.txt"
    target.write_text("locked", encoding="utf-8")
    failures = [PermissionError("first"), PermissionError("second")]
    factory_calls: list[tuple[Path, Exception]] = []
    produced: list[FileExistsError] = []
    real_errors = iter(failures)

    def locked_unlink(self: Path) -> None:
        """Fail every removal with the next scripted error."""
        raise next(real_errors)

    def build_error(path: Path, exc: Exception) -> FileExistsError:
        """Wrap the terminal failure in a FileExistsError."""
        error = FileExistsError(f"Could not remove {path}")
        factory_calls.append((path, exc))
        produced.append(error)
        return error

    monkeypatch.setattr(Path, "unlink", locked_unlink)

    with pytest.raises(FileExistsError) as raised:
        fs_retry.retry_unlink(
            target,
            config=fs_retry.RemovalRetryPolicy(max_attempts=2, retry_delay=0),
            exc_factory=build_error,
        )

    assert factory_calls == [(target, failures[-1])], (
        "the factory should receive the path and the last failure"
    )
    assert raised.value is produced[0]
    assert raised.value.__cause__ is failures[-1], "the wrapped error is the cause"
    assert sleeps == [0], "a zero delay is still a sleep call"


def test_robust_rmtree_treats_missing_child_as_success_when_root_remains(
    tmp_path: Path,
    scripted_rmtree: cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]],
    harness: LoggingHarness,
) -> None:
    """A FileNotFoundError report ends the loop even if the root survives."""
    target = tmp_path / "tree"
    target.mkdir()
    calls = scripted_rmtree([FileNotFoundError("child vanished")])

    fs_retry.robust_rmtree(
        target,
        config=fs_retry.RemovalRetryPolicy(max_attempts=2, retry_delay=0.5),
        logger=harness.logger,
    )

    assert calls == [target], "a missing file should not be retried"
    assert target.is_dir(), "the root itself was not removed, so it must remain"
    assert harness.sleeps == [], "no retry should follow a vanished-file report"
    assert harness.messages() == [], (
        "absence is not success, so nothing should be logged"
    )


def test_robust_rmtree_missing_root_reports_nothing(
    tmp_path: Path,
    scripted_rmtree: cabc.Callable[[cabc.Sequence[OSError | None]], list[Path]],
    harness: LoggingHarness,
) -> None:
    """An already-absent root is neither attempted nor reported as success."""
    missing = tmp_path / "absent"
    calls = scripted_rmtree([None])

    fs_retry.robust_rmtree(missing, logger=harness.logger)

    assert calls == [], "an absent root needs no removal attempt"
    assert harness.messages() == [], "an absent root is not a successful removal"


def test_robust_rmtree_unlinks_link_whose_target_is_not_a_directory(
    tmp_path: Path,
) -> None:
    """A link whose target path is invalid is treated as dangling."""
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    link = tmp_path / "link"
    if not hasattr(os, "symlink"):
        pytest.skip("Platform does not support symlinks")
    try:
        link.symlink_to(blocker / "child")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")

    fs_retry.robust_rmtree(
        link, config=fs_retry.RemovalRetryPolicy(max_attempts=1, retry_delay=0)
    )

    assert not os.path.lexists(link), "the unusable link entry should be removed"
    assert blocker.read_text(encoding="utf-8") == "file", "the target is untouched"


def test_retry_unlink_treats_not_a_directory_path_as_absent(tmp_path: Path) -> None:
    """A path below a regular file is absent, not an access failure."""
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")

    fs_retry.retry_unlink(
        blocker / "child",
        config=fs_retry.RemovalRetryPolicy(max_attempts=1, retry_delay=0),
    )

    assert blocker.read_text(encoding="utf-8") == "file", "the file must be untouched"


def test_retry_unlink_propagates_non_os_error_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: list[float],
) -> None:
    """Only filesystem errors are retried; programming errors surface at once."""
    target = tmp_path / "target.txt"
    target.write_text("data", encoding="utf-8")
    unexpected = RuntimeError("unexpected")
    calls: list[int] = []

    def exploding_unlink(self: Path) -> None:
        """Raise a non-filesystem error."""
        calls.append(1)
        raise unexpected

    monkeypatch.setattr(Path, "unlink", exploding_unlink)

    with pytest.raises(RuntimeError) as raised:
        fs_retry.retry_unlink(
            target, config=fs_retry.RemovalRetryPolicy(max_attempts=3, retry_delay=0.5)
        )

    assert raised.value is unexpected, "the original error should surface"
    assert calls == [1], "a non-filesystem error must not be retried"
    assert sleeps == [], "a non-filesystem error must not sleep"


def test_robust_rmtree_repairs_permissions_on_every_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: list[float],
) -> None:
    """Each rmtree attempt clears the read-only attribute it reports."""
    monkeypatch.setattr(fs_retry.path_utils, "IS_WINDOWS", True)
    target = tmp_path / "tree"
    target.mkdir()
    locked = target / "locked.txt"
    locked.write_text("locked", encoding="utf-8")
    chmod_modes: list[int] = []
    real_chmod = Path.chmod

    def recording_chmod(self: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        """Record the repair mode and apply it for real."""
        chmod_modes.append(mode)
        real_chmod(self, mode, follow_symlinks=follow_symlinks)

    def still_locked(path: str) -> None:
        """Fail the retried removal as a read-only entry would."""
        raise PermissionError(path)

    def fake_rmtree(
        path: Path, *, onexc: cabc.Callable[..., None] | None = None
    ) -> None:
        """Report one repair that does not make the entry removable."""
        assert onexc is not None, "robust_rmtree must pass an onexc handler"
        onexc(fs_retry.os.unlink, os.fspath(locked), PermissionError("locked"))
        pytest.fail("the repaired removal was expected to raise")

    monkeypatch.setattr(Path, "chmod", recording_chmod)
    monkeypatch.setattr(fs_retry.os, "unlink", still_locked)
    monkeypatch.setattr(fs_retry.shutil, "rmtree", fake_rmtree)

    with pytest.raises(fs_retry.RobustRmtreeError):
        fs_retry.robust_rmtree(
            target, config=fs_retry.RemovalRetryPolicy(max_attempts=2, retry_delay=0.5)
        )

    assert chmod_modes == [stat.S_IWRITE, stat.S_IWRITE], (
        "the repair should run on every attempt"
    )
    assert sleeps == [0.5], "the first failure should trigger one retry delay"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode inspection only")
def test_windows_repair_sets_write_mode_and_removes_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repaired entry is writable at removal and is actually deleted."""
    monkeypatch.setattr(fs_retry.path_utils, "IS_WINDOWS", True)
    target = tmp_path / "tree"
    nested = target / "nested"
    nested.mkdir(parents=True)
    locked = nested / "locked.txt"
    locked.write_text("locked", encoding="utf-8")
    locked.chmod(0o444)
    real_unlink = os.unlink
    modes_at_removal: list[int] = []

    def recording_unlink(path: str) -> None:
        """Record the mode of the entry the repair is about to remove."""
        modes_at_removal.append(stat.S_IMODE(os.lstat(path).st_mode))
        real_unlink(path)

    def fake_rmtree(
        path: Path, *, onexc: cabc.Callable[..., None] | None = None
    ) -> None:
        """Report one Windows-style failure, then empty the tree."""
        assert onexc is not None, "robust_rmtree must pass an onexc handler"
        onexc(recording_unlink, os.fspath(locked), PermissionError("locked"))
        nested.rmdir()
        target.rmdir()

    monkeypatch.setattr(fs_retry.os, "unlink", recording_unlink)
    monkeypatch.setattr(fs_retry.shutil, "rmtree", fake_rmtree)

    fs_retry.robust_rmtree(
        target, config=fs_retry.RemovalRetryPolicy(max_attempts=1, retry_delay=0)
    )

    assert modes_at_removal == [stat.S_IWRITE], (
        "the repair should make the entry writable before removing it"
    )
    assert not locked.exists(), "the repaired entry should be removed"
    assert not target.exists(), "the emptied tree should be removed"
