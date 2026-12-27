"""Unit tests for shim startup behaviour."""

from __future__ import annotations

import importlib
import io
import os
import platform as stdlib_platform
import subprocess
import sys
import typing as typ
from pathlib import Path

import pytest

from cmd_mox.environment import CMOX_IPC_SOCKET_ENV, CMOX_IPC_TIMEOUT_ENV
from cmd_mox.ipc import Invocation, IPCServer, Response

pytestmark = [pytest.mark.requires_unix_sockets]


class _FakeInput(io.StringIO):
    """StringIO that reports itself as a non-tty stream."""

    def isatty(self) -> bool:  # pragma: no cover - trivial
        """Report that this in-memory input is not a terminal."""
        return False


class _InteractiveInput:
    """Stub stdin that behaves like an interactive terminal."""

    def __init__(self) -> None:
        """Start with no read recorded."""
        self.read_called = False

    def isatty(self) -> bool:  # pragma: no cover - trivial
        """Report that this stub is an interactive terminal."""
        return True

    def read(self) -> str:  # pragma: no cover - defensive guard
        """Record the read attempt and fail, since terminals must not be read."""
        self.read_called = True
        msg = "stdin.read() should not be called for ttys"
        raise AssertionError(msg)


def test_main_reports_invocation_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``shim.main`` forwards invocation metadata and applies the response."""
    captured: dict[str, object] = {}

    def fake_invoke(
        invocation: Invocation, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Capture shim parameters and return the configured response.

        Returns
        -------
        Response
            The output and exit status expected by the test.
        """
        captured["invocation"] = invocation
        captured["timeout"] = timeout
        captured["deadline"] = deadline
        return Response(stdout="out", stderr="err", exit_code=7, env={"EXTRA": "42"})

    socket_path = tmp_path / "dummy.sock"
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    monkeypatch.delenv(CMOX_IPC_TIMEOUT_ENV, raising=False)
    monkeypatch.setenv("SAMPLE", "value")
    monkeypatch.delenv("EXTRA", raising=False)
    shim_path = tmp_path / "shims" / "git"
    monkeypatch.setattr(sys, "argv", [str(shim_path), "status", "--short"])
    monkeypatch.setattr(sys, "stdin", _FakeInput("payload"))
    shim = importlib.import_module("cmd_mox.shim")
    monkeypatch.setattr(shim, "invoke_server", fake_invoke)

    with pytest.raises(SystemExit) as excinfo:
        shim.main()

    assert isinstance(excinfo.value, SystemExit), (
        "shim.main should raise SystemExit to terminate the shim"
    )
    assert excinfo.value.code == 7, (
        "shim.main should exit with the server response code"
    )

    out = capsys.readouterr()
    assert out.out == "out", "shim.main should forward the response stdout"
    assert out.err == "err", "shim.main should forward the response stderr"
    assert os.environ["EXTRA"] == "42", (
        "shim.main should apply the response env to the process environment"
    )
    invocation = typ.cast("Invocation", captured["invocation"])
    assert invocation.command == "git", "shim should report its command name"
    assert invocation.args == ["status", "--short"], (
        "shim should report argv following the script name"
    )
    assert invocation.stdin == "payload", "shim should read non-tty stdin"
    assert invocation.env.get("SAMPLE") == "value", (
        "shim should capture the process environment"
    )
    timeout = typ.cast("float", captured["timeout"])
    assert 0 < timeout <= 5.0, "shim should apply the default five-second deadline"


def test_main_skips_interactive_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``shim.main`` does not read stdin when connected to a tty."""
    captured: dict[str, Invocation] = {}

    def fake_invoke(
        invocation: Invocation, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Capture the invocation and simulate a successful reply.

        Returns
        -------
        Response
            An empty successful response.
        """
        captured["invocation"] = invocation
        return Response(stdout="", stderr="", exit_code=0)

    socket_path = tmp_path / "dummy.sock"
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    monkeypatch.delenv(CMOX_IPC_TIMEOUT_ENV, raising=False)
    shim_path = tmp_path / "shims" / "alpha"
    monkeypatch.setattr(sys, "argv", [str(shim_path)])
    interactive = _InteractiveInput()
    monkeypatch.setattr(sys, "stdin", interactive)
    shim = importlib.import_module("cmd_mox.shim")
    monkeypatch.setattr(shim, "invoke_server", fake_invoke)

    with pytest.raises(SystemExit) as excinfo:
        shim.main()

    assert excinfo.value.code == 0, "shim.main should exit with code 0"
    invocation = captured["invocation"]
    assert not invocation.stdin, "shim should not read stdin for tty input"
    assert not interactive.read_called, (
        "shim should not call read() on interactive stdin"
    )


def test_main_honours_custom_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``shim.main`` applies non-default IPC timeout overrides."""
    captured: dict[str, float] = {}
    deadlines: list[float | None] = []

    def fake_invoke(
        invocation: Invocation, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Capture timeout arguments and return a response for the test.

        Returns
        -------
        Response
            A response carrying the configured standard output.
        """
        captured["timeout"] = timeout
        deadlines.append(deadline)
        return Response(stdout="custom", stderr="", exit_code=0)

    socket_path = tmp_path / "dummy.sock"
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(socket_path))
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, "1.75")
    monkeypatch.setattr(sys, "argv", ["shimcmd"])
    monkeypatch.setattr(sys, "stdin", _FakeInput("ignored"))
    shim = importlib.import_module("cmd_mox.shim")
    monkeypatch.setattr(shim, "invoke_server", fake_invoke)

    with pytest.raises(SystemExit) as excinfo:
        shim.main()

    assert excinfo.value.code == 0, "shim.main should exit with code 0"
    assert 0 < captured["timeout"] <= 1.75, (
        "shim should honour the CMOX_IPC_TIMEOUT_ENV deadline"
    )
    assert len(deadlines) == 1, "shim should pass one IPC deadline to its client"
    if os.name == "nt":
        assert deadlines[0] is None, "Windows should retain its cooperative timeout"
    else:
        assert isinstance(deadlines[0], float), (
            "shim should pass an absolute IPC deadline to its client"
        )
    out = capsys.readouterr()
    assert out.out == "custom", "shim.main should forward the response stdout"
    assert not out.err, "shim.main should not emit stderr for an empty response"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shim symlink behaviour")
def test_python_shim_name_does_not_shadow_stdlib_queue(tmp_path: Path) -> None:
    """A command named ``queue.py`` must not shadow queue during shim startup."""
    shim_module = importlib.import_module("cmd_mox.shim")
    shim_path = tmp_path / "queue.py"
    shim_path.symlink_to(shim_module.__file__)
    stdin_path = tmp_path / "stdin.txt"
    stdin_path.write_text("regular input", encoding="utf-8")
    socket_path = tmp_path / "ipc.sock"
    env = os.environ.copy()
    env[CMOX_IPC_SOCKET_ENV] = str(socket_path)
    env[CMOX_IPC_TIMEOUT_ENV] = "2.0"

    with IPCServer(socket_path), stdin_path.open(encoding="utf-8") as stdin:
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - executable path is a test-created local symlink
            [str(shim_path)],
            shell=False,
            stdin=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=False,
        )

    assert result.returncode == 0, f"queue.py shim failed with stderr: {result.stderr}"
    assert result.stdout == "queue.py", "Shim did not receive its IPC response"
    assert not result.stderr, "Queue module shadowing emitted an error"


def test_main_requires_socket_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``shim.main`` aborts when the IPC socket is undefined."""
    monkeypatch.delenv(CMOX_IPC_SOCKET_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["shimcmd"])
    monkeypatch.setattr(sys, "stdin", _FakeInput("irrelevant"))

    shim = importlib.import_module("cmd_mox.shim")

    with pytest.raises(SystemExit) as excinfo:
        shim.main()

    assert excinfo.value.code == 1, (
        "shim.main should exit with code 1 when the socket env is missing"
    )
    out = capsys.readouterr()
    assert "IPC socket not specified" in out.err, (
        "shim.main should report the missing socket on stderr"
    )


@pytest.mark.parametrize("raw_timeout", ["NaN", "0", "-1"])
def test_main_rejects_invalid_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_timeout: str,
) -> None:
    """``shim.main`` validates timeout overrides before connecting."""
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, str(tmp_path / "dummy.sock"))
    monkeypatch.setenv(CMOX_IPC_TIMEOUT_ENV, raw_timeout)
    monkeypatch.setattr(sys, "argv", ["shimcmd"])
    monkeypatch.setattr(sys, "stdin", _FakeInput("irrelevant"))

    shim = importlib.import_module("cmd_mox.shim")

    with pytest.raises(SystemExit) as excinfo:
        shim.main()

    assert excinfo.value.code == 1, (
        "shim.main should exit with code 1 for an invalid timeout"
    )
    out = capsys.readouterr()
    assert out.err == "IPC error: invalid CMOX_IPC_TIMEOUT\n", (
        "shim.main should emit a bounded invalid-timeout diagnostic"
    )


def test_package_platform_alias_cannot_shadow_stdlib() -> None:
    """The compatibility import must leave the standard library visible to shims."""
    import cmd_mox

    assert not (Path(cmd_mox.__file__).parent / "platform.py").exists(), (
        "the shim directory still shadows the standard-library module"
    )
    assert importlib.import_module("cmd_mox.platform") is cmd_mox.platform, (
        "the package lost its compatibility import"
    )
    assert importlib.import_module("platform") is stdlib_platform, (
        "the compatibility import displaced the standard-library module"
    )


def test_shim_import_defers_controller_until_public_api_use() -> None:
    """A fresh shim process needs no controller or doubles to make an IPC call."""
    probe = """
import sys
import cmd_mox.shim
for module in ('controller', 'test_doubles', 'expectations'):
    assert 'cmd_mox.' + module not in sys.modules, module
from cmd_mox import CmdMox, CommandDouble, Expectation
for cls in (CmdMox, CommandDouble, Expectation):
    assert getattr(cmd_mox, cls.__name__) is cls
"""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed probe and interpreter
        [sys.executable, "-c", probe],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
