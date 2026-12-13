"""Unit tests for the Cuprum passthrough launcher.

:mod:`cmd_mox._cuprum_execution` owns the one place CmdMox launches a real
child through Cuprum. These tests pin two things: that a successful launch
returns captured text and the child's exit status, and that every failure
Cuprum raises reaches :func:`cmd_mox.command_runner.execute_command` as an
exception whose builtin type it can translate.

A handful of real-process tests exercise Cuprum itself, so the adapter is
measured against the library rather than against a mock of it.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from cmd_mox._cuprum_execution import CommandOutcome, LaunchRequest, run_command

pytest.importorskip("cuprum")

pytestmark = [pytest.mark.requires_unix_sockets]

_PATH = {"PATH": os.environ.get("PATH", "")}


def _run(
    code: str,
    *,
    stdin: str = "",
    env: dict[str, str] | None = None,
    timeout: float = 30,
) -> CommandOutcome:
    """Run *code* through the launcher in a fresh Python child.

    Returns
    -------
    CommandOutcome
        The captured outcome from the launcher.
    """
    return run_command(
        LaunchRequest(
            executable=Path(sys.executable),
            arguments=["-c", code],
            stdin=stdin,
            env=env or _PATH,
            timeout=timeout,
        )
    )


def test_run_command_captures_stdout_and_exit_code() -> None:
    """A successful launch returns decoded output and the exit status."""
    outcome = _run("import sys; print('out'); print('err', file=sys.stderr)")

    assert outcome.exit_code == 0
    assert outcome.stdout == "out\n"
    assert outcome.stderr == "err\n"


def test_run_command_supplies_stdin() -> None:
    """The supplied stdin reaches the child unchanged."""
    outcome = _run(
        "import sys; sys.stdout.write(sys.stdin.read().upper())", stdin="mixed Case"
    )

    assert outcome.stdout == "MIXED CASE"


def test_run_command_preserves_nonzero_exit() -> None:
    """A non-zero child exit is returned, not raised."""
    outcome = _run("import sys; sys.exit(7)")

    assert outcome.exit_code == 7


def test_run_command_applies_exact_environment() -> None:
    """The child sees exactly the supplied environment, with nothing inherited."""
    outcome = _run(
        "import os; print(os.getenv('ONLY_THIS'), os.getenv('PATH'))",
        env={"ONLY_THIS": "yes", "PATH": "/usr/bin"},
    )

    assert outcome.stdout == "yes /usr/bin\n"


def test_run_command_raises_file_not_found(tmp_path: Path) -> None:
    """A missing executable surfaces as ``FileNotFoundError`` for the caller."""
    with pytest.raises(FileNotFoundError):
        run_command(
            LaunchRequest(
                executable=tmp_path / "missing",
                arguments=[],
                stdin="",
                env=_PATH,
                timeout=30,
            )
        )


def test_run_command_raises_permission_error(tmp_path: Path) -> None:
    """A non-executable file surfaces as ``PermissionError``."""
    plain = tmp_path / "plain"
    plain.write_text("#!/bin/sh\nexit 0\n")
    plain.chmod(0o644)

    with pytest.raises(PermissionError):
        run_command(
            LaunchRequest(
                executable=plain, arguments=[], stdin="", env=_PATH, timeout=30
            )
        )


def test_run_command_raises_timeout_error() -> None:
    """A timeout surfaces as a ``TimeoutError`` subclass carrying the duration."""
    with pytest.raises(TimeoutError) as excinfo:
        _run("import time; time.sleep(10)", timeout=0.3)

    assert getattr(excinfo.value, "timeout", None) == pytest.approx(0.3)


def test_run_command_rejects_undecodable_output(tmp_path: Path) -> None:
    """The locale-strict policy raises rather than replacing bad bytes."""
    script = tmp_path / "emit.py"
    script.write_text("import sys\nsys.stdout.buffer.write(b'\\xff')\n")

    with pytest.raises(UnicodeDecodeError):
        run_command(
            LaunchRequest(
                executable=Path(sys.executable),
                arguments=[str(script)],
                stdin="",
                env=_PATH,
                timeout=30,
            )
        )


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership")
def test_run_command_reaps_descendants_on_timeout(tmp_path: Path) -> None:
    """A timed-out command's descendants are reaped under group ownership."""
    marker = tmp_path / "grandchild-survived"
    script = tmp_path / "spawner.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        "'import time, pathlib, sys; time.sleep(2); "
        'pathlib.Path(sys.argv[1]).write_text("x")\', sys.argv[1]])\n'
        "time.sleep(10)\n"
    )

    with pytest.raises(TimeoutError):
        run_command(
            LaunchRequest(
                executable=Path(sys.executable),
                arguments=[str(script), str(marker)],
                stdin="",
                env=_PATH,
                timeout=0.5,
            )
        )
    time.sleep(2.5)
    assert not marker.exists(), "a descendant outlived the timeout"


def test_import_is_deferred(tmp_path: Path) -> None:
    """Importing the launcher does not import Cuprum.

    The shim imports ``command_runner`` for every mocked interaction, so a
    top-level Cuprum import would tax the fast path. This test pins the
    deferral the module docstring explains.
    """
    import subprocess

    code = (
        "import sys\n"
        "import cmd_mox._cuprum_execution\n"
        "print('cuprum imported:', 'cuprum' in sys.modules)\n"
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and literal code
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "cuprum imported: False"
