"""Validation tests for the environment replay attributes."""

from __future__ import annotations

import typing as typ

from cmd_mox.environment import EnvironmentManager, validate_env_attr

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_validate_env_attr_accepts_an_existing_directory(tmp_path: Path) -> None:
    """A directory-valued attribute validates without a message."""
    manager = EnvironmentManager()
    manager.shim_dir = tmp_path

    assert validate_env_attr(manager, "shim_dir") is None, (
        "an existing directory must validate"
    )


def test_validate_env_attr_reports_a_missing_directory() -> None:
    """An unset shim directory names the user-facing label."""
    manager = EnvironmentManager()
    manager.shim_dir = None

    assert validate_env_attr(manager, "shim_dir") == (
        "Replay shim directory is missing"
    ), "an unset shim directory must report its label"


def test_validate_env_attr_reports_a_nonexistent_directory(
    tmp_path: Path,
) -> None:
    """A path that does not exist carries the path in the message."""
    manager = EnvironmentManager()
    manager.shim_dir = tmp_path / "absent"

    assert validate_env_attr(manager, "shim_dir") == (
        f"Replay shim directory does not exist: {manager.shim_dir}"
    ), "a missing directory must report its path"


def test_validate_env_attr_reports_a_non_directory(tmp_path: Path) -> None:
    """A regular file is rejected as a shim directory."""
    file_path = tmp_path / "file"
    file_path.write_text("content")
    manager = EnvironmentManager()
    manager.shim_dir = file_path

    assert validate_env_attr(manager, "shim_dir") == (
        f"Replay shim directory is not a directory: {file_path}"
    ), "a file must be rejected as a shim directory"


def test_validate_env_attr_reports_a_missing_socket(tmp_path: Path) -> None:
    """A socket path only has to be set, not to exist."""
    manager = EnvironmentManager()
    manager.socket_path = None

    assert validate_env_attr(manager, "socket_path") == (
        "Replay socket path is missing"
    ), "an unset socket path must report its label"

    manager.socket_path = tmp_path / "does-not-exist.sock"
    assert validate_env_attr(manager, "socket_path") is None, (
        "a socket path need not exist"
    )


class _ManagerWithExtraAttribute(EnvironmentManager):
    """Manager exposing one attribute outside the validation rules."""

    extra_attr: str | None = None


def test_validate_env_attr_formats_an_unknown_attribute(
    tmp_path: Path,
) -> None:
    """An unknown attribute gets a spaced label and a missing-value error."""
    assert validate_env_attr(EnvironmentManager(), "mystery_attr") == (
        "Replay mystery attr is missing"
    ), "an unknown attribute must have a spaced label"

    manager = _ManagerWithExtraAttribute()
    manager.extra_attr = str(tmp_path / "absent" / "value")
    assert validate_env_attr(manager, "extra_attr") is None, (
        "a set unknown attribute must validate"
    )
