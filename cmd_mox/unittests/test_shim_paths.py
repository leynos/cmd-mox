"""Tests for shim argument and executable path resolution."""

from __future__ import annotations

import os
import sys
import typing as typ
from pathlib import Path

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox import _shim_runtime as shim
from cmd_mox import command_runner as runner
from cmd_mox.command_runner import validate_override_path as _validate_override_path
from cmd_mox.ipc import Response
from cmd_mox.unittests._shim_test_support import _DummyStdin

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.fixture
def directory_symlink(tmp_path: Path) -> Path:
    """Provide a directory symlink for override validation tests.

    Returns
    -------
    pathlib.Path
        The symlink to a directory.
    """
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    symlink = tmp_path / "dir-link"
    if not hasattr(os, "symlink"):
        pytest.skip("Platform does not support symlinks")
    try:
        symlink.symlink_to(target_dir, target_is_directory=True)
    except OSError as exc:  # pragma: no cover - windows without admin rights
        pytest.skip(f"Symlinks unavailable: {exc}")
    return symlink


@pytest.mark.parametrize(
    ("is_windows", "expected"),
    [
        (True, r"^literal^"),
        (False, r"^^^literal^^^^"),
    ],
    ids=["windows-collapses-carets", "posix-preserves-carets"],
)
def test_normalize_windows_arg_respects_platform(
    monkeypatch: pytest.MonkeyPatch,
    is_windows: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized platform, not a flag
    expected: str,
) -> None:
    """Carets should only be collapsed on Windows."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", is_windows)

    assert shim._normalize_windows_arg(r"^^^literal^^^^") == expected, (
        "caret normalization did not match the current platform"
    )


@pytest.mark.parametrize(
    ("is_windows", "expected_name"),
    [
        (True, "git.cmd"),
        (False, "git"),
    ],
    ids=["windows-batch-launcher", "posix-suffix-free-symlink"],
)
def test_shim_launcher_path_matches_the_platform_launcher_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    is_windows: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized platform, not a flag
    expected_name: str,
) -> None:
    """Shim lookups must name the launcher the platform actually creates."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", is_windows)

    launcher = path_utils.shim_launcher_path(tmp_path, "git")

    assert launcher == tmp_path / expected_name, (
        "the shim path must match the launcher created on this platform"
    )


def test_create_invocation_normalizes_windows_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invocation creation should collapse doubled carets on Windows."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    monkeypatch.setattr(sys, "argv", ["shim", r"foo^^^bar", r"arg^^^^"])
    monkeypatch.setenv("EXTRA", "1")
    monkeypatch.setattr(sys, "stdin", _DummyStdin("ignored", is_tty=True))

    invocation = shim._create_invocation("shim", timeout=1.0)

    assert invocation.args == [r"foo^bar", r"arg^"], (
        "Windows invocation arguments retained doubled carets"
    )


def test_build_search_path_posix_merges_with_colon_pathsep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_build_search_path should merge entries correctly on POSIX."""
    monkeypatch.setattr(shim.os, "pathsep", ":")
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", False)

    merged_path = " :/opt/bin::/custom/bin: "
    lookup_path = " :/usr/local/bin::/usr/bin: "

    result = runner._build_search_path(merged_path, lookup_path, shim_dir=None)

    assert result == ":".join([
        "/opt/bin",
        "/custom/bin",
        "/usr/local/bin",
        "/usr/bin",
    ]), "POSIX PATH entries were not merged and deduplicated"


def test_build_search_path_trims_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whitespace and empty entries should be removed without reordering."""
    monkeypatch.setattr(shim.os, "pathsep", ":")
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", False)

    merged_path = " :/usr/local/bin::/custom/bin: /another/bin :"

    result = runner._build_search_path(merged_path, "", shim_dir=None)

    assert result.split(":") == [
        "/usr/local/bin",
        "/custom/bin",
        "/another/bin",
    ], "PATH trimming changed entry order or retained empty entries"


def test_build_search_path_filters_shim_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Entries matching shim_dir should be removed from the merged PATH."""
    shim_dir = tmp_path / "shim"
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", False)
    merged_path = os.pathsep.join([os.fspath(shim_dir), "/usr/local/bin"])
    lookup_path = os.pathsep.join(["/custom/bin", os.fspath(shim_dir)])

    result = runner._build_search_path(merged_path, lookup_path, shim_dir=shim_dir)

    assert result.split(os.pathsep) == ["/usr/local/bin", "/custom/bin"], (
        "the shim directory was not filtered from PATH"
    )


def test_build_search_path_handles_missing_env_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """None or empty merged_path should fall back to lookup_path cleanly."""
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", False)
    lookup_path = os.pathsep.join(["/bin", "/usr/bin"])

    assert runner._build_search_path(None, lookup_path, shim_dir=None) == lookup_path, (
        "missing PATH should fall back to the command lookup path"
    )
    assert runner._build_search_path("", lookup_path, shim_dir=None) == lookup_path, (
        "empty PATH should fall back to the command lookup path"
    )


@pytest.mark.parametrize(
    ("factory", "expected_exit", "expected_message"),
    [
        (
            lambda tmp_path: tmp_path / "missing",  # missing file
            127,
            "not found",
        ),
        (
            lambda tmp_path: tmp_path,  # directory
            126,
            "invalid executable path",
        ),
    ],
    ids=["missing-file", "directory"],
)
def test_validate_override_path_reports_missing_or_invalid_targets(
    tmp_path: Path,
    factory: cabc.Callable[[Path], Path],
    expected_exit: int,
    expected_message: str,
) -> None:
    """Validate error handling for nonexistent and non-file overrides."""
    target = factory(tmp_path)
    result = _validate_override_path("tool", os.fspath(target))

    assert isinstance(result, Response), (
        "invalid override did not produce an error response"
    )
    assert result.exit_code == expected_exit, (
        "invalid override returned the wrong status"
    )
    assert expected_message in result.stderr, (
        "invalid override response was not diagnostic"
    )


def test_validate_override_path_rejects_directory_symlink(
    directory_symlink: Path,
) -> None:
    """Symlinks pointing at directories should be rejected as executables."""
    result = _validate_override_path("tool", os.fspath(directory_symlink))

    assert isinstance(result, Response), "directory symlink was not rejected"
    assert result.exit_code == 126, "directory symlink returned the wrong status"
    assert "invalid executable path" in result.stderr, (
        "directory symlink error was unclear"
    )


def test_validate_override_path_rejects_non_executable_file(tmp_path: Path) -> None:
    """Non-executable override files should surface an exit code of 126."""
    script = tmp_path / "tool"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o644)

    result = _validate_override_path("tool", os.fspath(script))

    assert isinstance(result, Response), "non-executable override was not rejected"
    assert result.exit_code == 126, "non-executable override returned the wrong status"
    assert "not executable" in result.stderr, (
        "non-executable override error was unclear"
    )


def test_validate_override_path_accepts_relative_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative paths are resolved against the current working directory."""
    script = tmp_path / "tool"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    monkeypatch.chdir(tmp_path)

    result = _validate_override_path("tool", "tool")

    assert isinstance(result, Path), "relative executable did not resolve to a path"
    assert result == script, "relative executable resolved to the wrong target"
    assert result.is_absolute(), "resolved executable path was not absolute"


def test_build_search_path_is_case_insensitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate entries differing only in case collapse on Windows."""
    monkeypatch.setattr(runner.os, "pathsep", ";")
    monkeypatch.setattr("cmd_mox._path_utils.IS_WINDOWS", True)
    shim_dir = tmp_path / "Shim"
    shim_dir.mkdir()

    env_path = ";".join([os.fspath(shim_dir), r"C:\Tools"])
    lookup_path = ";".join([r"c:\tools", r"C:\Other"])
    merged = runner._build_search_path(env_path, lookup_path, shim_dir)

    assert merged.split(";") == [r"C:\Tools", r"C:\Other"], (
        "Windows PATH merge retained the shim or duplicate entries"
    )
