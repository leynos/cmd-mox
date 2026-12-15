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

import dataclasses as dc
import json
import locale
import os
import subprocess
import sys
from pathlib import Path

import pytest

# Skip before importing the module under test: the module imports Cuprum
# lazily today, but the guard should not depend on that staying true.
pytest.importorskip("cuprum")

from cmd_mox._cuprum_execution import (
    CommandOutcome,
    LaunchRequest,
    run_command,
)

_PATH = {"PATH": os.environ.get("PATH", "")}
# Repository root, so child interpreters can import the checkout's cmd_mox.
REPO_ROOT = Path(__file__).resolve().parents[2]


_LAUNCH_PATHS = [
    pytest.param(True, id="cuprum"),
    pytest.param(False, id="fallback"),
]


@dc.dataclass(frozen=True, slots=True)
class _RunOptions:
    """The launch inputs a test varies, kept together as one argument.

    Bundling them keeps :func:`_run` within CodeScene's argument limit while
    each call site still names only the inputs it cares about.
    """

    stdin: str = ""
    env: dict[str, str] | None = None
    timeout: float = 30
    cuprum_available: bool = True


def _run(code: str, options: _RunOptions | None = None) -> CommandOutcome:
    """Run *code* through the launcher in a fresh Python child.

    ``options.cuprum_available`` selects the launch path explicitly, the same
    flag the shim threads from :func:`warm`, so a test can exercise the
    standard-library fallback without patching module state.

    Returns
    -------
    CommandOutcome
        The captured outcome from the launcher.
    """
    options = options or _RunOptions()
    return run_command(
        LaunchRequest(
            executable=Path(sys.executable),
            arguments=["-c", code],
            stdin=options.stdin,
            env=options.env or _PATH,
            timeout=options.timeout,
            cuprum_available=options.cuprum_available,
        )
    )


_DIFFERENTIAL_CASES = [
    pytest.param(
        "import sys; print('out'); print('err', file=sys.stderr)", "", id="ok"
    ),
    pytest.param("import sys; sys.exit(7)", "", id="nonzero-exit"),
    pytest.param(
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
        "mixed Case",
        id="stdin",
    ),
    pytest.param(
        "import sys; sys.stdout.buffer.write(b'a\\r\\nb\\rc\\n')", "", id="newlines"
    ),
    pytest.param(
        "import sys; sys.stderr.write('warn'); sys.exit(3)", "", id="stderr-exit"
    ),
]


@pytest.mark.parametrize(("code", "stdin"), _DIFFERENTIAL_CASES)
def test_cuprum_and_fallback_paths_agree(code: str, stdin: str) -> None:
    """The Cuprum and standard-library paths return an identical outcome.

    This is the equivalence invariant the module documents: a caller cannot
    tell which launch path ran. Both paths run the same real child on the same
    input, and their ``CommandOutcome`` must match in stdout, stderr and exit
    code. The Cuprum call is also proved to have taken the Cuprum path: only
    the fallback call records a ``fallback`` launch event, so a Cuprum call that
    silently fell back (for example because importing ``StdinInput`` failed)
    would fail this test.
    """
    from cmd_mox.ipc import _observability

    base = LaunchRequest(
        executable=Path(sys.executable),
        arguments=["-c", code],
        stdin=stdin,
        env=_PATH,
        timeout=30,
    )

    with _observability.capture_events() as cuprum_events:
        via_cuprum = run_command(dc.replace(base, cuprum_available=True))
    cuprum_paths = [
        event.outcome
        for event in cuprum_events
        if getattr(event, "operation", "") == "ipc.passthrough.launch"
    ]
    assert cuprum_paths == ["cuprum"], (
        f"the Cuprum call did not run through Cuprum: {cuprum_paths}"
    )

    with _observability.capture_events() as fallback_events:
        via_fallback = run_command(dc.replace(base, cuprum_available=False))
    fallback_paths = [
        event.outcome
        for event in fallback_events
        if getattr(event, "operation", "") == "ipc.passthrough.launch"
    ]
    assert fallback_paths == ["fallback"], (
        f"the fallback call did not record its launch path: {fallback_paths}"
    )

    assert via_cuprum == via_fallback, (
        f"the launch paths disagree for {code!r}: {via_cuprum} != {via_fallback}"
    )


def test_run_command_captures_stdout_and_exit_code() -> None:
    """A successful launch returns decoded output and the exit status."""
    outcome = _run("import sys; print('out'); print('err', file=sys.stderr)")

    assert outcome.exit_code == 0
    assert outcome.stdout == "out\n"
    assert outcome.stderr == "err\n"


@pytest.mark.parametrize("cuprum_available", _LAUNCH_PATHS)
def test_run_command_supplies_stdin(*, cuprum_available: bool) -> None:
    """The supplied stdin reaches the child unchanged, on either launch path."""
    outcome = _run(
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
        _RunOptions(stdin="mixed Case", cuprum_available=cuprum_available),
    )

    assert outcome.stdout == "MIXED CASE", "the child did not receive its stdin"


@pytest.mark.parametrize("cuprum_available", _LAUNCH_PATHS)
def test_run_command_preserves_nonzero_exit(*, cuprum_available: bool) -> None:
    """A non-zero child exit is returned, not raised, on either launch path."""
    outcome = _run(
        "import sys; sys.exit(7)", _RunOptions(cuprum_available=cuprum_available)
    )

    assert outcome.exit_code == 7, "the exit status was not preserved"


def test_run_command_translates_newlines_like_text_mode() -> None:
    """CRLF and bare CR reach the caller as LF, as ``text=True`` produced."""
    outcome = _run("import sys; sys.stdout.buffer.write(b'a\\r\\nb\\rc\\n')")

    assert outcome.stdout == "a\nb\nc\n", "universal newlines were not applied"


def test_encode_stdin_matches_platform_linesep() -> None:
    """Stdin translation turns LF into the platform separator, and no more."""
    from cmd_mox._cuprum_execution import _encode_stdin

    translated = _encode_stdin("a\nb")

    assert translated == "a" + os.linesep + "b"


@pytest.mark.skipif(os.name != "nt", reason="Windows text-mode stdin translation")
def test_run_command_translates_stdin_bytes_on_windows() -> None:
    r"""On Windows the child receives CRLF on stdin, as `text=True` produced.

    The prior ``subprocess.run(text=True)`` wrote ``\\n`` through a text writer
    that translated it to ``os.linesep`` (``\\r\\n`` on Windows). Cuprum's
    ``StdinInput`` encodes the string directly, so the adapter must translate;
    this reads the raw bytes the child actually receives.
    """
    outcome = _run(
        "import sys; sys.stdout.write(repr(sys.stdin.buffer.read()))",
        _RunOptions(stdin="a\nb"),
    )

    assert outcome.stdout == repr(b"a\r\nb")


def test_warm_reports_unavailable_and_elapsed_on_slow_import_failure(
    tmp_path: Path,
) -> None:
    """``warm`` never raises and reports unavailability with the elapsed time.

    The shim extends its IPC deadline by ``warm().elapsed``. If a slow failing
    import reported zero elapsed, its cost would be charged to the caller's
    budget and a later successful child could not be reported. A broken
    ``cuprum`` whose ``__init__`` sleeps then raises must therefore return
    ``available=False`` with the elapsed time, so the shim both extends its
    deadline and selects the fallback.
    """
    broken = tmp_path / "cuprum"
    broken.mkdir()
    (broken / "__init__.py").write_text(
        "import time\n"
        "time.sleep(0.2)\n"
        "msg = 'broken native extension'\n"
        "raise ImportError(msg)\n"
    )
    code = (
        "import sys\n"
        "sys.path.insert(0, BROKEN)\n"
        "from cmd_mox import _cuprum_execution as m\n"
        "outcome = m.warm()\n"
        "ok = outcome.available is False and outcome.elapsed >= 0.15\n"
        "sys.exit(0 if ok else 4)\n"
    )
    script = tmp_path / "probe.py"
    script.write_text(code.replace("BROKEN", repr(str(tmp_path))))
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr


def test_run_command_falls_back_when_cuprum_is_unavailable(tmp_path: Path) -> None:
    """A system Python without Cuprum still runs the real command.

    The POSIX shim is a ``#!/usr/bin/env python3`` script, so it may run under an
    interpreter that cannot import the virtual environment's Cuprum. This runs a
    child interpreter with Cuprum made unimportable (an empty directory placed
    first on ``PYTHONPATH`` with ``cuprum`` shadowed by a module that raises) and
    checks the launch still runs the real command.

    The fallback path is exercised directly here, because making Cuprum
    unimportable in-process would also disable the Cuprum branch this test file
    otherwise relies on.
    """
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "cuprum.py").write_text(
        "raise ModuleNotFoundError('No module named cuprum', name='cuprum')\n"
    )
    script = tmp_path / "probe.py"
    template = (
        "import sys\n"
        "sys.path.insert(0, SHADOW)\n"
        "from pathlib import Path\n"
        "from cmd_mox._cuprum_execution import LaunchRequest, run_command\n"
        "out = run_command(LaunchRequest(executable=Path(PYEXE), "
        "arguments=['-c', 'import sys; sys.stdout.write(\"fallback\")'], "
        "stdin='', env={'PATH': '/usr/bin'}, timeout=30))\n"
        "sys.stdout.write(out.stdout)\n"
        "sys.exit(0 if out.stdout == 'fallback' else 3)\n"
    )
    script.write_text(
        template.replace("SHADOW", repr(str(shadow))).replace(
            "PYEXE", repr(sys.executable)
        )
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "fallback", "the fallback did not run the child"


def test_partial_cuprum_install_falls_back_instead_of_raising(
    tmp_path: Path,
) -> None:
    """A partially installed Cuprum runs the fallback rather than raising.

    The regression this guards: an earlier selector probed ``cuprum.sh``,
    which imported successfully, while the launch then imported
    ``StdinInput`` from the package top level and failed, so a partial
    installation surfaced as exit 126 instead of running the fallback. The
    shim here is a ``cuprum`` package whose ``__init__`` imports cleanly and
    whose ``sh`` submodule is present, but whose top level never defines
    ``StdinInput``: ``import cuprum.sh`` succeeds while
    ``from cuprum import StdinInput`` raises. Selection must treat that as
    "Cuprum unusable" and run the standard-library launch.
    """
    shadow = tmp_path / "shadow"
    package = shadow / "cuprum"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "# Partial install: provides sh but not the top-level launch symbols.\n"
    )
    (package / "sh.py").write_text("VALUE = 1\n")
    script = tmp_path / "probe.py"
    template = (
        "import sys\n"
        "sys.path.insert(0, SHADOW)\n"
        "from pathlib import Path\n"
        "from cmd_mox._cuprum_execution import LaunchRequest, run_command\n"
        "out = run_command(LaunchRequest(executable=Path(PYEXE), "
        "arguments=['-c', 'import sys; sys.stdout.write(\"fallback\")'], "
        "stdin='', env={'PATH': '/usr/bin'}, timeout=30))\n"
        "sys.stdout.write(out.stdout)\n"
        "sys.exit(0 if out.stdout == 'fallback' else 3)\n"
    )
    script.write_text(
        template.replace("SHADOW", repr(str(shadow))).replace(
            "PYEXE", repr(sys.executable)
        )
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "fallback", (
        "a partial Cuprum install did not fall back to the standard library"
    )


def test_fallback_records_one_launch_event_without_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Taking the fallback records one launch event and never logs.

    The event goes to the in-process observability registry, never through a
    logger: a shim runs in the launched command's process, so a configured
    handler could route a log record to stderr and corrupt the command's
    output. This spies on the seam's own ``_LOGGER.info`` rather than a root
    handler, because ``emit`` logs at INFO and a default root handler filters
    that level out; spying catches the call regardless of level, so replacing
    ``record`` with ``emit`` would fail this test.
    """
    from cmd_mox import _cuprum_execution
    from cmd_mox.ipc import _observability

    logged: list[tuple[object, ...]] = []

    def spy_info(*args: object, **kwargs: object) -> None:
        """Record any call to the seam's INFO logger."""
        logged.append((*args, kwargs))

    monkeypatch.setattr(_observability._LOGGER, "info", spy_info)

    with _observability.capture_events() as events:
        _cuprum_execution.run_command(
            LaunchRequest(
                executable=Path(sys.executable),
                arguments=["-c", "import sys; sys.stdout.write('ok')"],
                stdin="",
                env=_PATH,
                timeout=30,
                cuprum_available=False,
            )
        )

    launch_events = [
        event
        for event in events
        if getattr(event, "operation", "") == "ipc.passthrough.launch"
    ]
    assert len(launch_events) == 1, "the launch did not record exactly one event"
    assert launch_events[0].outcome == "fallback", "the launch path was mislabelled"
    assert logged == [], f"the launch logged through the seam logger: {logged}"


@pytest.mark.parametrize("cuprum_available", _LAUNCH_PATHS)
def test_run_command_applies_exact_environment(
    monkeypatch: pytest.MonkeyPatch, *, cuprum_available: bool
) -> None:
    """The child sees exactly the supplied environment, nothing inherited.

    A sentinel set in the *parent* process must not leak into the child, which
    is what distinguishes ``EnvMode.REPLACE`` from ``OVERLAY`` on the Cuprum
    path and what pins ``env=`` rather than inheritance on the fallback path:
    either way the parent environment must be absent.
    """
    monkeypatch.setenv("CMOX_TEST_SENTINEL", "leaked")
    outcome = _run(
        "import os; print(os.getenv('ONLY_THIS'), os.getenv('PATH'), "
        "os.getenv('CMOX_TEST_SENTINEL'))",
        _RunOptions(
            env={"ONLY_THIS": "yes", "PATH": "/usr/bin"},
            cuprum_available=cuprum_available,
        ),
    )

    assert outcome.stdout == "yes /usr/bin None\n", (
        "the parent environment leaked into the child (not REPLACE)"
    )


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


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows has no executable bit; a non-executable file raises OSError 193",
)
def test_run_command_raises_permission_error(tmp_path: Path) -> None:
    """A non-executable file surfaces as ``PermissionError`` on POSIX."""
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
        _run("import time; time.sleep(10)", _RunOptions(timeout=0.3))

    assert getattr(excinfo.value, "timeout", None) == pytest.approx(0.3)


def test_fallback_timeout_maps_to_124_with_a_real_child(tmp_path: Path) -> None:
    """A real fallback child that overruns its deadline maps to 124.

    This times out an actual sleeping child through the standard-library
    fallback (Cuprum shadowed), not an injected ``TimeoutExpired``, and checks
    that ``execute_command`` reports the required 124 and message.
    """
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "cuprum.py").write_text("raise ModuleNotFoundError('x', name='cuprum')\n")
    template = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, SHADOW)\n"
        "from cmd_mox.command_runner import LaunchOptions, execute_command\n"
        "from cmd_mox.ipc import Invocation\n"
        "inv = Invocation(command='sleepy', "
        "args=['-c', 'import time; time.sleep(10)'], stdin='', env={})\n"
        "resp = execute_command(Path(sys.executable), inv, {'PATH': '/usr/bin'}, "
        "LaunchOptions(timeout=0.3))\n"
        "ok = resp.exit_code == 124 and 'timeout after 0.3 seconds' in resp.stderr\n"
        "sys.exit(0 if ok else 5)\n"
    )
    script = tmp_path / "fbt.py"
    script.write_text(template.replace("SHADOW", repr(str(shadow))))
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr


def _byte_invalid_under(encoding: str) -> bytes:
    """Return a single byte that *encoding* rejects under strict errors.

    Picking the byte from the active encoding keeps the test honest on any
    host: ``0xff`` is invalid UTF-8 but a valid cp1252 ``ÿ``, so a fixed byte
    would pass on Linux and fail on a cp1252 Windows host for the wrong reason.

    Returns
    -------
    bytes
        One byte the encoding cannot decode strictly.

    Notes
    -----
    When the encoding maps every byte from 0x80 to 0xff (for example
    ISO-8859-1), no undecodable byte exists, so the caller's assertion cannot
    be exercised and the caller is skipped.
    """
    for candidate in range(0x80, 0x100):
        try:
            bytes([candidate]).decode(encoding, "strict")
        except UnicodeDecodeError:
            return bytes([candidate])
    pytest.skip(f"{encoding} decodes every high byte; strict decoding is untestable")


def test_run_command_rejects_undecodable_output(tmp_path: Path) -> None:
    """The locale-strict policy raises rather than replacing bad bytes."""
    bad = _byte_invalid_under(locale.getpreferredencoding(do_setlocale=False))
    script = tmp_path / "emit.py"
    script.write_text(f"import sys\nsys.stdout.buffer.write({bad!r})\n")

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


@pytest.mark.skipif(os.name == "nt", reason="POSIX session inheritance")
def test_run_command_inherits_the_callers_session() -> None:
    """The child stays in the caller's session, keeping the terminal reachable.

    ``ProcessGroupPolicy.OWN_GROUP`` would reap a timed-out command's
    descendants, but it also detaches the child from the controlling terminal.
    The launch this replaces inherited the session, so the adapter keeps
    ``INHERIT``; this test pins that choice against a future change.
    """
    code = "import os; print(int(os.getsid(0) == os.getpid()))"
    outcome = _run(code)

    assert outcome.stdout.strip() == "0", "the child formed its own session"


def test_import_failure_records_a_bounded_category(
    tmp_path: Path,
) -> None:
    """A failed import records a closed-set category, duration and no message.

    The event must not carry the exception message, which can hold a path or
    other installation detail. Only the sanitized class maps to a bounded
    category, so the counter cardinality stays fixed. A ``ModuleNotFoundError``
    is mapped to ``module_not_found`` and the duration is recorded in
    milliseconds.
    """
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "cuprum.py").write_text(
        "raise ModuleNotFoundError('secret path /home/x', name='cuprum')\n"
    )
    script = tmp_path / "probe.py"
    # The probe writes the captured events as JSON for the parent to assert on,
    # because the capture context lives in the child interpreter.
    template = (
        "import json, sys\n"
        "sys.path.insert(0, SHADOW)\n"
        "from cmd_mox.ipc import _observability\n"
        "from cmd_mox import _cuprum_execution\n"
        "buf = []\n"
        "with _observability.capture_events() as events:\n"
        "    outcome = _cuprum_execution.warm()\n"
        "    buf = [\n"
        "        {'operation': e.operation, 'outcome': e.outcome,\n"
        "         'error_category': e.error_category, 'duration_ms': e.duration_ms}\n"
        "        for e in events\n"
        "    ]\n"
        "print(json.dumps({'available': outcome.available, 'events': buf}))\n"
    )
    script.write_text(template.replace("SHADOW", repr(str(shadow))))
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["available"] is False, "the broken import was reported available"
    import_events = [
        e for e in report["events"] if e["operation"] == "ipc.passthrough.import"
    ]
    assert len(import_events) == 1, "the import did not record exactly one event"
    event = import_events[0]
    assert event["outcome"] == "unavailable", (
        f"a failed import was reported as {event['outcome']!r}, not 'unavailable'"
    )
    assert event["error_category"] == "module_not_found", (
        "a missing module did not map to its bounded category"
    )
    assert isinstance(event["duration_ms"], (int, float)), "no import duration"
    assert "secret path" not in json.dumps(report), "the exception message leaked"


def test_import_error_category_is_bounded() -> None:
    """Every import failure maps to a fixed category, message never inspected."""
    from cmd_mox._cuprum_execution import _import_error_category

    cases = [
        (ModuleNotFoundError("x"), "module_not_found"),
        (ImportError("x"), "import_error"),
        (OSError("x"), "os_error"),
        (ValueError("x"), "other"),
    ]
    for exc, expected in cases:
        actual = _import_error_category(exc)
        assert actual == expected, (
            f"{type(exc).__name__} mapped to {actual!r}, expected {expected!r}"
        )


def test_import_is_deferred(tmp_path: Path) -> None:
    """Importing the launcher does not import Cuprum.

    The shim imports ``command_runner`` for every mocked interaction, so a
    top-level Cuprum import would tax the fast path. This test pins the
    deferral the module docstring explains.
    """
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
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "cuprum imported: False"
