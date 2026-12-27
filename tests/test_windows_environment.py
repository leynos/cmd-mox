"""Windows-specific unit tests for the environment manager."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cmd_mox import CmdMox, EnvironmentManager, create_shims
from cmd_mox.environment import _ensure_windows_pathext

pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="Windows-only environment tests"
)


def _collect_pathext(value: str) -> set[str]:
    """Return the upper-cased, non-empty PATHEXT entries in *value* as a set."""
    return {item.strip().upper() for item in value.split(os.pathsep) if item.strip()}


def test_environment_manager_injects_cmd_into_pathext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EnvironmentManager should ensure PATHEXT recognises .CMD launchers."""
    monkeypatch.setenv("PATHEXT", ".COM;.EXE")

    with EnvironmentManager():
        pathext = os.environ["PATHEXT"]
        assert ".CMD" in _collect_pathext(pathext), (
            "'.CMD' should be in _collect_pathext(pathext)"
        )

    assert os.environ["PATHEXT"] == ".COM;.EXE", (
        "os.environ['PATHEXT'] should equal '.COM;.EXE'"
    )


def test_environment_manager_handles_empty_pathext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EnvironmentManager should handle empty PATHEXT and inject .CMD."""
    monkeypatch.setenv("PATHEXT", "")

    with EnvironmentManager():
        pathext = os.environ["PATHEXT"]
        assert ".CMD" in _collect_pathext(pathext), (
            "'.CMD' should be in _collect_pathext(pathext)"
        )

    assert not os.environ["PATHEXT"], "Unexpected os.environ['PATHEXT']"


def test_environment_manager_handles_missing_pathext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EnvironmentManager should handle missing PATHEXT and inject .CMD."""
    monkeypatch.delenv("PATHEXT", raising=False)

    with EnvironmentManager():
        pathext = os.environ.get("PATHEXT", "")
        assert ".CMD" in _collect_pathext(pathext), (
            "'.CMD' should be in _collect_pathext(pathext)"
        )

    assert "PATHEXT" not in os.environ, "'PATHEXT' should be absent from os.environ"


def test_ensure_windows_pathext_appends_missing_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ensure_windows_pathext should append .CMD to existing PATHEXT entries."""
    monkeypatch.setenv("PATHEXT", ".COM;.EXE")
    original = os.environ.copy()

    _ensure_windows_pathext(original)

    pathext = os.environ["PATHEXT"]
    assert _collect_pathext(pathext) == {".COM", ".EXE", ".CMD"}, (
        "_collect_pathext(pathext) should equal {'.COM', '.EXE', '.CMD'}"
    )
    assert original["PATHEXT"] == ".COM;.EXE", (
        "original['PATHEXT'] should equal '.COM;.EXE'"
    )


def test_ensure_windows_pathext_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling _ensure_windows_pathext twice should not duplicate entries."""
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.CMD")
    original = os.environ.copy()

    _ensure_windows_pathext(original)

    pathext = os.environ["PATHEXT"]
    assert pathext == ".COM;.EXE;.CMD", "pathext should equal '.COM;.EXE;.CMD'"


def test_ensure_windows_pathext_populates_default_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ensure_windows_pathext should supply a sane default when PATHEXT is absent."""
    monkeypatch.delenv("PATHEXT", raising=False)
    original = os.environ.copy()

    _ensure_windows_pathext(original)

    pathext = os.environ.get("PATHEXT", "")
    assert ".CMD" in _collect_pathext(pathext), (
        "'.CMD' should be in _collect_pathext(pathext)"
    )
    assert "PATHEXT" not in original, "'PATHEXT' should be absent from original"


def test_create_windows_shim_emits_batch_launcher() -> None:
    """Windows shims are emitted as CRLF-delimited batch launchers."""
    with EnvironmentManager() as env:
        assert env.shim_dir is not None, "env.shim_dir should not be None"
        create_shims(env.shim_dir, ["cmd-mock"])

        shim_path = Path(env.shim_dir) / "cmd-mock.cmd"
        assert shim_path.exists(), "Expected shim_path.exists()"
        contents = shim_path.read_bytes()
        assert contents.startswith(b"@echo off\r\n"), (
            "Expected contents.startswith(b'@echo off\\r\\n')"
        )
        assert b'set "CMOX_SHIM_COMMAND=%~n0"\r\n' in contents, (
            "b'set \"CMOX_SHIM_COMMAND=%~n0\"\\r\\n' should be in contents"
        )
        assert contents.endswith(b"%*\r\n"), "Expected contents.endswith(b'%*\\r\\n')"


def test_late_registration_writes_launcher_once() -> None:
    """A matching launcher is reused across repeated registrations."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.replay()
        mox.register_command("tool")
        assert mox.environment.shim_dir is not None, (
            "mox.environment.shim_dir should not be None"
        )
        launcher = Path(mox.environment.shim_dir) / "tool.cmd"
        first_contents = launcher.read_bytes()
        first_stat = launcher.lstat()

        mox.register_command("tool")

        second_stat = launcher.lstat()
        assert launcher.read_bytes() == first_contents, (
            "launcher.read_bytes() should equal first_contents"
        )
        assert (second_stat.st_dev, second_stat.st_ino) == (
            first_stat.st_dev,
            first_stat.st_ino,
        ), "Reusing a healthy launcher must preserve its file identity"


def test_late_registration_reports_foreign_launcher_collision() -> None:
    """A foreign .cmd entry raises and is preserved byte for byte."""
    with CmdMox(verify_on_exit=False) as mox:
        mox.replay()
        assert mox.environment.shim_dir is not None, (
            "mox.environment.shim_dir should not be None"
        )
        foreign = Path(mox.environment.shim_dir) / "other.cmd"
        foreign.write_bytes(b"foreign launcher")

        with pytest.raises(FileExistsError, match="not a cmd-mox launcher"):
            mox.register_command("other")

        assert foreign.read_bytes() == b"foreign launcher", (
            "foreign.read_bytes() should equal b'foreign launcher'"
        )


def test_environment_manager_accepts_case_tweaked_shim_dir() -> None:
    """Cleanup should work even if shim_dir casing changes mid-test."""
    with EnvironmentManager() as env:
        assert env.shim_dir is not None, "env.shim_dir should not be None"
        original = Path(env.shim_dir)
        env.shim_dir = Path(str(env.shim_dir).upper())
    assert not original.exists(), "Unexpected original.exists()"
