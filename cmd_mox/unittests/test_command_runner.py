"""Unit tests for :mod:`cmd_mox.command_runner`."""

from __future__ import annotations

import dataclasses as dc
import subprocess
import typing as typ
from pathlib import Path

import pytest

from cmd_mox._cuprum_execution import CommandOutcome, LaunchRequest
from cmd_mox.command_runner import (
    LaunchOptions,
    execute_command,
    prepare_environment,
    resolve_command_path,
    resolve_command_with_override,
)
from cmd_mox.controller import CmdMox
from cmd_mox.ipc import Invocation, Response

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc


def _patch_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    fake: cabc.Callable[..., object],
) -> None:
    """Patch ``run_command`` where ``execute_command`` imports it."""
    monkeypatch.setattr("cmd_mox._cuprum_execution.run_command", fake)


@dc.dataclass
class CommandTestScenario:
    """Test case data for invalid command scenarios."""

    command: str
    which_result: str | None
    create_file: bool
    exit_code: int
    stderr: str

    def get_which_result_for_file_creation(self) -> str:
        """Return ``which_result`` when a file should be created.

        Returns
        -------
        str
            The command path returned by ``which``.
        """
        assert self.create_file
        assert self.which_result is not None
        return self.which_result


# Error conditions for resolving commands via shutil.which
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            CommandTestScenario(
                command="missing",
                which_result=None,
                create_file=False,
                exit_code=127,
                stderr="missing: not found",
            ),
            id="missing",
        ),
        pytest.param(
            CommandTestScenario(
                command="dummy",
                which_result="dummy",
                create_file=True,
                exit_code=126,
                stderr="dummy: not executable",
            ),
            id="non-executable",
        ),
    ],
)
def test_resolve_command_path_error_conditions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: CommandTestScenario,
) -> None:
    """Resolution reports the shim's not-found and not-executable contracts."""
    if scenario.create_file:
        dummy = tmp_path / scenario.get_which_result_for_file_creation()
        dummy.write_text("echo hi")
        dummy.chmod(0o644)
        result_path = str(dummy)
    else:
        result_path = scenario.which_result

    monkeypatch.setattr(
        "cmd_mox.command_runner.shutil.which", lambda cmd, path=None: result_path
    )

    response = resolve_command_path(scenario.command, str(tmp_path))

    assert isinstance(response, Response)
    assert response.exit_code == scenario.exit_code
    assert response.stderr == scenario.stderr


def test_resolve_command_path_accepts_relative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Relative results from ``shutil.which`` should be resolved successfully."""
    script = tmp_path / "rel"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "cmd_mox.command_runner.shutil.which",
        lambda command, path=None: "./rel" if command == "rel" else None,
    )

    resolved = resolve_command_path("rel", str(tmp_path))
    assert resolved == script


def test_resolve_command_path_accepts_absolute(tmp_path: Path) -> None:
    """Absolute command paths should be validated directly."""
    script = tmp_path / "absolute"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)

    resolved = resolve_command_path(str(script), "/usr/bin")
    assert resolved == script.resolve()


def test_resolve_command_path_rejects_missing_absolute(tmp_path: Path) -> None:
    """Missing absolute paths should surface a 127 exit code."""
    missing = tmp_path / "missing"

    result = resolve_command_path(str(missing), "/usr/bin")
    assert isinstance(result, Response)
    assert result.exit_code == 127


def test_resolve_command_path_rejects_invalid_relative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Relative paths must still resolve to executable files."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "cmd_mox.command_runner.shutil.which",
        lambda command, path=None: "./missing" if command == "missing" else None,
    )

    result = resolve_command_path("missing", str(tmp_path))
    assert isinstance(result, Response)
    assert result.exit_code == 127


def test_resolve_command_with_override_uses_override(tmp_path: Path) -> None:
    """Overrides should bypass PATH lookups entirely."""
    script = tmp_path / "real"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)

    resolved = resolve_command_with_override("tool", "/usr/bin", str(script))
    assert resolved == script.resolve()


def test_resolve_command_with_override_reports_errors(tmp_path: Path) -> None:
    """Invalid overrides should return error responses."""
    missing = tmp_path / "nope"

    result = resolve_command_with_override("tool", "/usr/bin", str(missing))
    assert isinstance(result, Response)
    assert result.exit_code == 127
    assert result.stderr == "tool: not found"


def test_directory_override_is_not_an_executable(tmp_path: Path) -> None:
    """A directory can have execute permission without being a program."""
    result = resolve_command_with_override("tool", "", str(tmp_path))
    assert isinstance(result, Response)
    assert (result.exit_code, result.stderr) == (126, "tool: invalid executable path")


def test_absolute_path_diagnostic_preserves_command_name(tmp_path: Path) -> None:
    """An absolute lookup reports the original absent command."""
    command = str(tmp_path / "missing")
    result = resolve_command_path(command, "")
    assert isinstance(result, Response)
    assert result.stderr == f"{command}: not found"


def test_lookup_uses_the_supplied_search_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an override the request path wins over the ambient one."""
    monkeypatch.setenv("PATH", "")
    script = tmp_path / "probe.exe"
    script.touch(mode=0o755)
    assert resolve_command_with_override(script.name, str(tmp_path), None) == script


def test_environment_overlay_precedence() -> None:
    """The launch preserves the original path unless explicitly overridden."""
    assert prepare_environment("bin", {"A": "new"}, {"A": "old", "B": "keep"}) == {
        "PATH": "bin",
        "A": "new",
        "B": "keep",
    }


def test_default_timeout_reaches_the_passthrough_directive() -> None:
    """The shim must receive the documented child timeout."""
    mox = CmdMox()
    spy = mox.spy("probe").passthrough()
    response = mox._prepare_passthrough(spy, Invocation("probe", [], "", {}))
    assert response.passthrough is not None
    assert response.passthrough.timeout == pytest.approx(30.0)


def test_execute_command_delegates_to_passthrough_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_command forwards its arguments to the Cuprum adapter unchanged."""
    captured: dict[str, object] = {}

    def fake_run(request: LaunchRequest) -> CommandOutcome:
        """Capture the launch request and return a configured outcome."""
        captured.update(
            resolved=request.executable,
            args=request.arguments,
            stdin=request.stdin,
            env=request.env,
            timeout=request.timeout,
            cuprum_available=request.cuprum_available,
        )
        return CommandOutcome(stdout="ok", stderr="diagnostic", exit_code=7)

    _patch_passthrough(monkeypatch, fake_run)

    invocation = Invocation(command="missing", args=["a"], stdin="x", env={})
    response = execute_command(
        Path("/bin/true"),
        invocation,
        {"VAR": "x"},
        LaunchOptions(timeout=7.5, cuprum_available=False),
    )

    assert response.stdout == "ok"
    assert captured["resolved"] == Path("/bin/true")
    assert captured["args"] == ["a"]
    assert captured["stdin"] == "x"
    assert captured["timeout"] == pytest.approx(7.5)
    assert captured["env"] == {"VAR": "x"}
    assert captured["cuprum_available"] is False
    assert (response.stderr, response.exit_code) == ("diagnostic", 7)
    assert response.env == {"VAR": "x"}


@dc.dataclass(frozen=True)
class _TranslationScenario:
    """One exception the passthrough boundary must translate."""

    factory: cabc.Callable[[], BaseException]
    command: str
    exit_code: int
    stderr: str


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            _TranslationScenario(
                factory=lambda: TimeoutError("timed out"),
                command="sleepy",
                exit_code=124,
                stderr="sleepy: timeout after 30 seconds",
            ),
            id="timeout",
        ),
        pytest.param(
            _TranslationScenario(
                factory=lambda: subprocess.TimeoutExpired("sleepy", 0.25),
                command="sleepy",
                exit_code=124,
                stderr="sleepy: timeout after 0.25 seconds",
            ),
            id="child-reported-timeout",
        ),
        pytest.param(
            _TranslationScenario(
                factory=FileNotFoundError,
                command="missing",
                exit_code=127,
                stderr="missing: not found",
            ),
            id="file_not_found",
        ),
        pytest.param(
            _TranslationScenario(
                factory=lambda: PermissionError("denied"),
                command="restricted",
                exit_code=126,
                stderr="restricted: denied",
            ),
            id="permission_error",
        ),
        pytest.param(
            _TranslationScenario(
                factory=lambda: OSError("oops"),
                command="broken",
                exit_code=126,
                stderr="broken: execution failed: oops",
            ),
            id="os_error",
        ),
        pytest.param(
            _TranslationScenario(
                factory=lambda: RuntimeError("boom"),
                command="weird",
                exit_code=126,
                stderr="weird: unexpected error: boom",
            ),
            id="unexpected_exception",
        ),
    ],
)
def test_execute_command_translates_adapter_failures(
    monkeypatch: pytest.MonkeyPatch, scenario: _TranslationScenario
) -> None:
    """A failure from the Cuprum adapter still becomes the shim's contract."""

    def fake_run(*_args: object, **_kwargs: object) -> CommandOutcome:
        """Raise the scenario's exception instead of launching a child."""
        raise scenario.factory()

    _patch_passthrough(monkeypatch, fake_run)

    invocation = Invocation(command=scenario.command, args=[], stdin="", env={})
    response = execute_command(
        Path("/bin/true"),
        invocation,
        {"PATH": "/test/bin"},
        LaunchOptions(timeout=30),
    )

    assert response.exit_code == scenario.exit_code
    assert response.stderr == scenario.stderr
    assert response.env == {"PATH": "/test/bin"}


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [
        pytest.param(0.5, "0.5", id="fractional"),
        pytest.param(5.0, "5", id="whole_float"),
        pytest.param(30, "30", id="integer"),
    ],
)
def test_execute_command_formats_timeout_from_exception(
    monkeypatch: pytest.MonkeyPatch, timeout: float, expected: str
) -> None:
    """A timeout reports the duration Cuprum raised, without truncation."""

    def fake_run(*_args: object, **_kwargs: object) -> CommandOutcome:
        """Raise a ``TimeoutError`` carrying its own timeout attribute."""
        error = TimeoutError("timed out")
        typ.cast("typ.Any", error).timeout = timeout
        raise error

    _patch_passthrough(monkeypatch, fake_run)

    invocation = Invocation(command="sleepy", args=[], stdin="", env={})
    response = execute_command(
        Path("/bin/true"),
        invocation,
        {"PATH": "/test/bin"},
        LaunchOptions(timeout=timeout),
    )

    assert response.exit_code == 124
    assert response.stderr == f"sleepy: timeout after {expected} seconds"


def test_execute_command_maps_fallback_timeout_to_124(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback's ``subprocess.TimeoutExpired`` also maps to 124.

    ``subprocess.TimeoutExpired`` is not a ``TimeoutError``, so without explicit
    handling the standard-library fallback's timeout would surface as a generic
    126 instead of the required 124 and timeout message.
    """
    import subprocess

    def fake_run(*_args: object, **_kwargs: object) -> CommandOutcome:
        """Raise the standard library's timeout, as the fallback does."""
        raise subprocess.TimeoutExpired(cmd=["sleepy"], timeout=2.5)

    _patch_passthrough(monkeypatch, fake_run)

    invocation = Invocation(command="sleepy", args=[], stdin="", env={})
    response = execute_command(
        Path("/bin/true"),
        invocation,
        {"PATH": "/test/bin"},
        LaunchOptions(timeout=2.5),
    )

    assert response.exit_code == 124
    assert response.stderr == "sleepy: timeout after 2.5 seconds"
