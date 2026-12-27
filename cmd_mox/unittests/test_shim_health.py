"""Unit tests for platform-aware shim health inspection and late repair."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cmd_mox import _path_utils as path_utils
from cmd_mox import shim_publish, shimgen
from cmd_mox.shimgen import ShimHealth, ShimInspectionError

_MATCHING_LAUNCHER_REWRITE_MESSAGE = "matching launcher must not be rewritten"
_SAFE_COMMAND_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_", min_size=1, max_size=24
)
_WINDOWS_LAUNCHER_BYTES = shimgen._expected_windows_launcher_bytes()
_LAUNCHER_PAYLOADS = st.one_of(st.just(_WINDOWS_LAUNCHER_BYTES), st.binary(max_size=64))


def _platform(*, is_windows: bool, launcher_bytes: bytes = b"") -> shimgen.ShimPlatform:
    """Return a shim platform with explicit layout and health inputs."""
    return shimgen.ShimPlatform(
        is_windows=is_windows,
        template=shimgen.SHIM_PATH,
        launcher_bytes=launcher_bytes,
    )


def test_ensure_shim_requires_existing_directory(tmp_path: pathlib.Path) -> None:
    """A missing shim directory is rejected before launcher work."""
    with pytest.raises(FileNotFoundError, match=r"^Shim directory does not exist"):
        shimgen.ensure_shim(tmp_path / "missing", "git")


def test_ensure_shim_requires_shim_template(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing shim template is rejected before destination inspection."""
    monkeypatch.setattr(shimgen, "SHIM_PATH", tmp_path / "missing-shim")

    with pytest.raises(FileNotFoundError, match="Shim template not found"):
        shimgen.ensure_shim(tmp_path, "git")


def test_ensure_shim_validates_command_name(tmp_path: pathlib.Path) -> None:
    """An unsafe command name is rejected before destination inspection."""
    with pytest.raises(ValueError, match="Invalid command name"):
        shimgen.ensure_shim(tmp_path, "../evil")


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_ensure_shim_creates_posix_symlink(tmp_path: pathlib.Path) -> None:
    """ensure_shim creates a symlink when no entry exists yet."""
    link = shimgen.ensure_shim(tmp_path, "git")

    assert link == tmp_path / "git"
    assert link.is_symlink()
    assert link.resolve() == shimgen.SHIM_PATH


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_ensure_shim_keeps_healthy_posix_symlink(tmp_path: pathlib.Path) -> None:
    """An existing live symlink is reused without being recreated."""
    link = tmp_path / "git"
    link.symlink_to(shimgen.SHIM_PATH)
    before = link.lstat()

    assert shimgen.ensure_shim(tmp_path, "git") == link

    after = link.lstat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert link.resolve() == shimgen.SHIM_PATH


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_ensure_shim_repairs_broken_posix_symlink(tmp_path: pathlib.Path) -> None:
    """A dangling symlink is replaced with a link to the shim template."""
    link = tmp_path / "git"
    link.symlink_to(tmp_path / "missing")
    assert not link.exists()

    assert shimgen.ensure_shim(tmp_path, "git") == link
    assert link.resolve() == shimgen.SHIM_PATH


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_ensure_shim_rejects_posix_collision(tmp_path: pathlib.Path) -> None:
    """A non-symlink entry is reported and preserved."""
    collision = tmp_path / "git"
    collision.write_text("foreign")

    with pytest.raises(FileExistsError, match="already exists and is not a symlink"):
        shimgen.ensure_shim(tmp_path, "git")

    assert collision.read_text() == "foreign"


def test_ensure_shim_keeps_matching_windows_launcher(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launcher matching the generator's bytes is reused unchanged."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = shimgen.ensure_shim(tmp_path, "git")
    original = launcher.read_bytes()

    before = launcher.lstat()

    def fail_publish(*args: object, **kwargs: object) -> pathlib.Path:
        """Fail if ensure_shim tries to republish a matching launcher."""
        raise AssertionError(_MATCHING_LAUNCHER_REWRITE_MESSAGE)

    monkeypatch.setattr(shim_publish, "publish_launcher", fail_publish)

    assert shimgen.ensure_shim(tmp_path, "git") == launcher

    after = launcher.lstat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert launcher.read_bytes() == original


def test_ensure_shim_rejects_foreign_windows_launcher(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign .cmd entry is reported and preserved byte for byte."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    launcher.write_bytes(b"foreign")

    with pytest.raises(FileExistsError, match="not a cmd-mox launcher") as caught:
        shimgen.ensure_shim(tmp_path, "git")
    assert str(launcher) in str(caught.value)

    assert launcher.read_bytes() == b"foreign"


def test_inspect_shim_rejects_symlinked_windows_launcher(
    tmp_path: pathlib.Path,
) -> None:
    """A link to otherwise valid launcher bytes is still foreign."""
    target = tmp_path / "real.cmd"
    target.write_bytes(shimgen._expected_windows_launcher_bytes())
    link = tmp_path / "git.cmd"
    try:
        link.symlink_to(target)
    except OSError as exc:  # pragma: no cover - Windows without symlink privilege
        pytest.skip(f"symlinks unavailable: {exc}")

    health = shimgen.inspect_shim(
        tmp_path,
        "git",
        platform=_platform(
            is_windows=True,
            launcher_bytes=shimgen._expected_windows_launcher_bytes(),
        ),
    )

    assert health is ShimHealth.FOREIGN


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_inspect_shim_classifies_posix_entries(tmp_path: pathlib.Path) -> None:
    """POSIX inspection distinguishes healthy, repairable, and foreign entries."""
    link = tmp_path / "git"
    link.symlink_to(shimgen.SHIM_PATH)
    platform = _platform(is_windows=False)

    def health() -> ShimHealth:
        """Classify the entry currently occupying the shim path."""
        return shimgen.inspect_shim(tmp_path, "git", platform=platform)

    assert health() is ShimHealth.HEALTHY

    link.unlink()
    assert health() is ShimHealth.REPAIRABLE

    link.symlink_to(tmp_path / "missing")
    assert health() is ShimHealth.REPAIRABLE

    link.unlink()
    link.write_text("foreign")
    assert health() is ShimHealth.FOREIGN


def test_inspect_shim_classifies_windows_launchers(tmp_path: pathlib.Path) -> None:
    """Windows inspection compares launcher bytes and treats symlinks as foreign."""
    expected = shimgen._expected_windows_launcher_bytes()
    platform = _platform(is_windows=True, launcher_bytes=expected)

    def health() -> ShimHealth:
        """Classify the entry currently occupying the launcher path."""
        return shimgen.inspect_shim(tmp_path, "git", platform=platform)

    assert health() is ShimHealth.REPAIRABLE

    launcher = tmp_path / "git.cmd"
    launcher.write_bytes(expected)
    assert health() is ShimHealth.HEALTHY

    launcher.write_bytes(b"foreign")
    assert health() is ShimHealth.FOREIGN


def test_inspect_shim_performs_no_writes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows inspection must not create, remove, rename, or chmod anything."""
    expected = shimgen._expected_windows_launcher_bytes()
    (tmp_path / "healthy.cmd").write_bytes(expected)
    (tmp_path / "foreign.cmd").write_bytes(b"foreign")
    platform = _platform(is_windows=True, launcher_bytes=expected)

    def refuse_write(*args: object, **kwargs: object) -> None:
        """Fail the test if inspection attempts a filesystem mutation."""
        msg = "inspect_shim must not write to the filesystem"
        raise AssertionError(msg)

    for name in (
        "write_bytes",
        "write_text",
        "unlink",
        "symlink_to",
        "chmod",
        "rename",
        "replace",
    ):
        monkeypatch.setattr(pathlib.Path, name, refuse_write)
    monkeypatch.setattr(os, "chmod", refuse_write)

    assert (
        shimgen.inspect_shim(tmp_path, "healthy", platform=platform)
        is ShimHealth.HEALTHY
    )
    assert (
        shimgen.inspect_shim(tmp_path, "absent", platform=platform)
        is ShimHealth.REPAIRABLE
    )
    assert (tmp_path / "healthy.cmd").read_bytes() == expected
    assert (tmp_path / "foreign.cmd").read_bytes() == b"foreign"


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
def test_inspect_shim_performs_no_writes_on_posix_links(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX inspection leaves the link and its target untouched."""
    link = tmp_path / "git"
    link.symlink_to(shimgen.SHIM_PATH)
    before = link.lstat()
    platform = _platform(is_windows=False)

    def refuse_write(*args: object, **kwargs: object) -> None:
        """Fail the test if inspection attempts a filesystem mutation."""
        msg = "inspect_shim must not write to the filesystem"
        raise AssertionError(msg)

    for name in ("unlink", "symlink_to", "rename", "replace"):
        monkeypatch.setattr(pathlib.Path, name, refuse_write)

    health = shimgen.inspect_shim(tmp_path, "git", platform=platform)
    assert health is ShimHealth.HEALTHY

    after = link.lstat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert link.resolve() == shimgen.SHIM_PATH


def test_ensure_shim_reports_windows_read_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable launcher raises a dedicated inspection error."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    launcher.write_bytes(b"foreign")

    def fail_read_bytes(self: pathlib.Path) -> bytes:
        """Simulate a launcher the process cannot read."""
        raise OSError("unreadable")

    monkeypatch.setattr(pathlib.Path, "read_bytes", fail_read_bytes)

    with pytest.raises(
        ShimInspectionError, match="Cannot inspect shim launcher"
    ) as excinfo:
        shimgen.ensure_shim(tmp_path, "git")

    assert isinstance(excinfo.value.__cause__, OSError)


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
@pytest.mark.parametrize("target_kind", ["file", "directory"])
def test_ensure_shim_repairs_foreign_posix_symlink(
    tmp_path: pathlib.Path, target_kind: str
) -> None:
    """A symlink to a live foreign target is repaired, not treated as healthy."""
    target = tmp_path / f"foreign-{target_kind}"
    if target_kind == "directory":
        target.mkdir()
    else:
        target.write_text("foreign")

    link = tmp_path / "git"
    link.symlink_to(target)

    assert shimgen.ensure_shim(tmp_path, "git") == link
    assert link.resolve() == shimgen.SHIM_PATH


@pytest.mark.skipif(path_utils.IS_WINDOWS, reason="POSIX symlink semantics only")
@given(name=_SAFE_COMMAND_NAME)
@settings(max_examples=25, deadline=None)
def test_ensure_shim_is_idempotent_for_generated_names(name: str) -> None:
    """Repeating ensure_shim preserves one healthy link for any safe name."""
    with tempfile.TemporaryDirectory() as directory:
        shim_dir = pathlib.Path(directory)
        first = shimgen.ensure_shim(shim_dir, name)
        second = shimgen.ensure_shim(shim_dir, name)

        assert first == second
        assert first.resolve() == shimgen.SHIM_PATH
        assert (
            shimgen.inspect_shim(shim_dir, name, platform=_platform(is_windows=False))
            is ShimHealth.HEALTHY
        )


@given(payload=_LAUNCHER_PAYLOADS)
@settings(max_examples=25, deadline=None)
@example(payload=_WINDOWS_LAUNCHER_BYTES)
def test_windows_launcher_health_compares_exact_bytes(payload: bytes) -> None:
    """Only the exact generated launcher bytes count as healthy on Windows."""
    expected = _WINDOWS_LAUNCHER_BYTES
    with tempfile.TemporaryDirectory() as directory:
        shim_dir = pathlib.Path(directory)
        (shim_dir / "git.cmd").write_bytes(payload)

        health = shimgen.inspect_shim(
            shim_dir,
            "git",
            platform=_platform(is_windows=True, launcher_bytes=expected),
        )

    expected_health = ShimHealth.HEALTHY if payload == expected else ShimHealth.FOREIGN
    assert health is expected_health


def test_bulk_creation_replaces_while_ensure_shim_preserves(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bulk creation replaces a foreign launcher; late registration preserves it."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    launcher.write_bytes(b"foreign")

    created = shimgen.create_shims(tmp_path, ["git"])

    assert created["git"].read_bytes() == shimgen._expected_windows_launcher_bytes()

    launcher.write_bytes(b"foreign")
    with pytest.raises(FileExistsError, match="not a cmd-mox launcher") as caught:
        shimgen.ensure_shim(tmp_path, "git")
    assert str(launcher) in str(caught.value)
    assert caught.value.__cause__ is None
    assert launcher.read_bytes() == b"foreign"


def test_ensure_shim_preserves_a_launcher_created_after_inspection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign launcher appearing between inspection and write is preserved."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    original_inspect = shimgen.inspect_shim
    inspections = 0

    def racing_inspect(
        directory: pathlib.Path,
        name: str,
        *,
        platform: shimgen.ShimPlatform,
    ) -> ShimHealth:
        """Create a foreign launcher after the first, read-only inspection."""
        nonlocal inspections
        health = original_inspect(directory, name, platform=platform)
        inspections += 1
        if inspections == 1:
            launcher.write_bytes(b"foreign")
        return health

    monkeypatch.setattr(shimgen, "inspect_shim", racing_inspect)

    with pytest.raises(FileExistsError, match="not a cmd-mox launcher") as caught:
        shimgen.ensure_shim(tmp_path, "git")
    assert str(launcher) in str(caught.value)

    assert isinstance(caught.value.__cause__, FileExistsError)
    assert inspections == 2
    assert launcher.read_bytes() == b"foreign"


def test_ensure_shim_accepts_a_matching_launcher_created_after_inspection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching launcher appearing during the write is reused, not replaced."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    expected = shimgen._expected_windows_launcher_bytes()
    original_inspect = shimgen.inspect_shim
    inspections = 0

    def racing_inspect(
        directory: pathlib.Path,
        name: str,
        *,
        platform: shimgen.ShimPlatform,
    ) -> ShimHealth:
        """Create a matching launcher after the first, read-only inspection."""
        nonlocal inspections
        health = original_inspect(directory, name, platform=platform)
        inspections += 1
        if inspections == 1:
            launcher.write_bytes(expected)
        return health

    monkeypatch.setattr(shimgen, "inspect_shim", racing_inspect)

    assert shimgen.ensure_shim(tmp_path, "git") == launcher

    assert inspections == 2
    assert launcher.read_bytes() == expected


def test_ensure_shim_preserves_a_launcher_created_before_publish(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launcher created just before the atomic link is preserved."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    original_link = os.link

    def racing_link(
        src: str | os.PathLike[str] | bytes,
        dst: str | os.PathLike[str] | bytes,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Create a foreign launcher, then let the real link report it."""
        launcher.write_bytes(b"foreign")
        original_link(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(os, "link", racing_link)

    with pytest.raises(FileExistsError, match="not a cmd-mox launcher") as caught:
        shimgen.ensure_shim(tmp_path, "git")
    assert str(launcher) in str(caught.value)

    assert launcher.read_bytes() == b"foreign"


def test_failed_launcher_publish_leaves_no_partial_or_temp(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed publish leaves neither the launcher nor its temporary file."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"
    original_link = os.link
    original_rename = pathlib.Path.rename

    def failing_link(
        src: str | os.PathLike[str] | bytes,
        dst: str | os.PathLike[str] | bytes,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Fail hard linking as on a volume without hard-link support."""
        msg = "hard links unsupported"
        raise OSError(msg)

    def failing_rename(self: pathlib.Path, target: pathlib.Path) -> None:
        """Fail the fallback publish like a full disk."""
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(os, "link", failing_link)
    monkeypatch.setattr(pathlib.Path, "rename", failing_rename)

    with pytest.raises(OSError, match="disk full"):
        shimgen.ensure_shim(tmp_path, "git")

    assert not launcher.exists()
    assert not list(tmp_path.glob(".*.tmp"))

    monkeypatch.setattr(os, "link", original_link)
    monkeypatch.setattr(pathlib.Path, "rename", original_rename)
    assert shimgen.ensure_shim(tmp_path, "git") == launcher


def test_publish_falls_back_to_rename_when_hard_links_are_unsupported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAT and exFAT volumes publish through the Windows rename fallback."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"

    def unsupported_link(
        src: str | os.PathLike[str] | bytes,
        dst: str | os.PathLike[str] | bytes,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Fail hard linking as on a volume without hard-link support."""
        msg = "hard links unsupported"
        raise OSError(msg)

    monkeypatch.setattr(os, "link", unsupported_link)

    assert shimgen.ensure_shim(tmp_path, "git") == launcher
    assert launcher.read_bytes() == shimgen._expected_windows_launcher_bytes()
    assert not list(tmp_path.glob(".*.tmp"))


def test_publish_fallback_preserves_a_concurrent_launcher(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename fallback refuses an entry created before publication."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    launcher = tmp_path / "git.cmd"

    def unsupported_link(
        src: str | os.PathLike[str] | bytes,
        dst: str | os.PathLike[str] | bytes,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Fail hard linking as on a volume without hard-link support."""
        msg = "hard links unsupported"
        raise OSError(msg)

    def racing_rename(self: pathlib.Path, target: pathlib.Path) -> None:
        """Create a foreign launcher, then refuse to replace it."""
        launcher.write_bytes(b"foreign")
        msg = "exists"
        raise FileExistsError(msg)

    monkeypatch.setattr(os, "link", unsupported_link)
    monkeypatch.setattr(pathlib.Path, "rename", racing_rename)

    with pytest.raises(FileExistsError, match="not a cmd-mox launcher") as caught:
        shimgen.ensure_shim(tmp_path, "git")
    assert str(launcher) in str(caught.value)

    assert launcher.read_bytes() == b"foreign"


def test_ensure_shim_publishes_a_long_command_name(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long command name does not overflow the temporary component limit."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    name = "a" * 242

    launcher = shimgen.ensure_shim(tmp_path, name)

    assert launcher.name == f"{name}.cmd"
    assert launcher.read_bytes() == shimgen._expected_windows_launcher_bytes()
    assert not list(tmp_path.glob(".*.tmp"))


def test_launcher_bytes_preserve_batch_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the batch prologue, argument forwarding and CRLF delimiters."""
    monkeypatch.setattr(sys, "executable", "py.exe")
    monkeypatch.setattr(shimgen, "SHIM_PATH", pathlib.Path("shim.py"))
    assert shimgen._expected_windows_launcher_bytes() == (
        b"@echo off\r\n"
        b":: Delayed expansion is disabled to preserve literal exclamation marks in\r\n"
        b":: user arguments. Enabling it would consume carets during %* expansion,\r\n"
        b":: changing the argv seen by Python when shims pass arguments through.\r\n"
        b"setlocal ENABLEEXTENSIONS DISABLEDELAYEDEXPANSION\r\n"
        b'set "CMOX_SHIM_COMMAND=%~n0"\r\n'
        b'"py.exe" "shim.py" %*\r\n'
    )


def test_launcher_retry_diagnostics(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report the locked file and recovery instructions through the shim logger."""
    retry = mock.Mock()
    monkeypatch.setattr(shimgen, "retry_unlink", retry)
    path = shimgen._create_windows_shim(tmp_path, "git", _platform(is_windows=True))
    assert retry.call_args.kwargs["logger"] is shimgen.logger
    error = shimgen._launcher_unlink_error(path, PermissionError("locked"))
    assert str(error) == (
        f"Failed to remove existing launcher {path!r}: locked\n"
        "The file may be in use or locked. Please close any "
        "processes using it and try again."
    )


def test_launcher_collision_messages(tmp_path: pathlib.Path) -> None:
    """Identify the entry preventing each platform from creating a launcher."""
    with pytest.raises(FileExistsError, match="already exists and is not a file"):
        shimgen._validate_launcher_path(tmp_path)
    (tmp_path / "git").touch()
    with pytest.raises(FileExistsError, match="already exists and is not a symlink"):
        shimgen._create_posix_symlink(tmp_path, "git", _platform(is_windows=False))
    with pytest.raises(ValueError, match=r"^Duplicate command names detected"):
        shimgen.validate_command_uniqueness(["Git", "git"], is_windows=True)


def test_template_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Add only execute bits and preserve the original failure on denial."""
    template = mock.Mock()
    template.stat.return_value.st_mode = 0o640
    monkeypatch.setattr(shimgen.os, "access", lambda *_: False)
    shimgen._ensure_shim_template_ready(template)
    template.chmod.assert_called_once_with(0o751)
    template.chmod.side_effect = OSError("denied")
    with pytest.raises(PermissionError, match="Cannot make shim executable") as caught:
        shimgen._ensure_shim_template_ready(template)
    assert caught.value.__cause__ is template.chmod.side_effect


def test_deprecation_points_to_caller(tmp_path: pathlib.Path) -> None:
    """Attribute migration advice to the code invoking the old API."""
    # Mutation trampolines add frames, so observe the requested stack level.
    with mock.patch.object(shimgen.warnings, "warn") as warn:
        shimgen.create_shim_symlinks(tmp_path, [])
    warn.assert_called_once_with(
        "create_shim_symlinks is deprecated; use create_shims instead",
        DeprecationWarning,
        stacklevel=2,
    )


def test_windows_publish_uses_shim_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage repairs next to their destination for atomic publication."""
    publish = mock.Mock()
    monkeypatch.setattr(shimgen, "publish_launcher", publish)
    shimgen._repair_shim(tmp_path, "git", _platform(is_windows=True))
    assert publish.call_args.args[0] == tmp_path


def test_portable_separators(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject portable and alternate separators on a simulated host."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)
    assert shimgen._current_platform().launcher_bytes == b""
    monkeypatch.setattr(os, "sep", "\\")
    monkeypatch.setattr(os, "altsep", ":")
    for name in ("a/b", "a:b"):
        with pytest.raises(ValueError, match="separator"):
            shimgen._validate_no_path_separators(name, "separator")
