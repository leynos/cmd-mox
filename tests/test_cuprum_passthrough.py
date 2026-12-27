"""Real-process evidence that Cuprum and CmdMox compose in both directions.

CmdMox's passthrough path now runs the real command through Cuprum, so the
existing tests exercise one direction. These tests exercise the opposite one:
a caller uses Cuprum to invoke a CmdMox shim and receives the mocked answer.
That direction does not assume both libraries share an internal launch path,
which keeps the verification independent rather than circular.

Cuprum resolves a program in this order: an explicit ``catalogue`` argument,
then the innermost active ``scoped(catalogue=...)``, then ``DEFAULT_CATALOGUE``.
The shim is therefore bound through a catalogue, and resolved on the child's
``PATH`` at launch, exactly as a reader's own test would resolve it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import typing as typ

import pytest

from cmd_mox.environment import CMOX_REAL_COMMAND_ENV_PREFIX

cuprum = pytest.importorskip("cuprum")

pytest_plugins = ("cmd_mox.pytest_plugin",)

pytestmark = [
    pytest.mark.requires_unix_sockets,
    pytest.mark.skipif(os.name == "nt", reason="POSIX PATH shim resolution"),
]

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from cmd_mox.controller import CmdMox


def _command(program: str) -> typ.Any:  # ruff: ignore[any-type] - Cuprum's builder return type
    """Return a Cuprum command builder for *program*.

    Parameters
    ----------
    program : str
        Program name to add to a per-test catalogue.

    Returns
    -------
    callable
        A Cuprum builder that yields a runnable command.
    """
    catalogue = cuprum.ProgramCatalogue.from_programs(
        cuprum.Program(program), name="cmd-mox-compat"
    )
    return cuprum.sh.make(cuprum.Program(program), catalogue=catalogue)


def test_cuprum_runs_a_cmd_mox_shim(cmd_mox: CmdMox) -> None:
    """A Cuprum command resolves and runs a CmdMox shim placed on PATH."""
    cmd_mox.stub("greet").returns(stdout="mocked hello")

    result = _command("greet")().run_sync()

    assert result.ok, "Cuprum reported a failed run for a mocked command"
    assert result.stdout == "mocked hello", "Cuprum saw the mocked stdout"
    assert cmd_mox.journal[0].command == "greet", "CmdMox recorded the command name"


def test_cuprum_pipeline_with_a_cmd_mox_stage(cmd_mox: CmdMox) -> None:
    """A Cuprum pipeline can carry a CmdMox shim as one stage."""
    cmd_mox.stub("emit").returns(stdout="hello\n")
    upper = _command(sys.executable)(
        "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"
    )

    result = (_command("emit")() | upper).run_sync()

    assert result.ok, "the pipeline reported a failed stage"
    assert result.stdout == "HELLO\n", "the shim output reached the next stage"


def test_cuprum_observes_cmd_mox_passthrough(
    cmd_mox: CmdMox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Cuprum command drives a passthrough spy and sees the real output.

    The real command runs through the Cuprum adapter, and CmdMox records the
    invocation. This is the one test where the same call passes through both
    libraries, so it doubles as an integration check of the adapter.
    """
    spy = cmd_mox.spy("realpython").passthrough()
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}realpython", sys.executable)

    result = _command("realpython")(
        "-c", "import sys; sys.stdout.write('real')"
    ).run_sync()

    assert result.ok, "the passthrough command failed"
    assert result.stdout == "real", "the real command's output was captured"
    assert spy.call_count == 1, "the spy recorded exactly one call"
    spy.assert_called_with("-c", "import sys; sys.stdout.write('real')")


@pytest.mark.parametrize("ipc_timeout", ["0.5", "1.0"])
def test_real_passthrough_reports_under_tight_ipc_budget(
    cmd_mox: CmdMox, monkeypatch: pytest.MonkeyPatch, ipc_timeout: str
) -> None:
    """A real passthrough reports its result despite a tight IPC budget.

    Cuprum's import (~300 ms) would otherwise be charged against the shim's
    anchored ``CMOX_IPC_TIMEOUT`` and leave no budget to report a successful
    child. This drives the real shim, real child and real IPC server, and
    requires the invocation to be recorded (proving the result was reported)
    even when the budget is smaller than the import cost.
    """
    from cmd_mox.unittests._env_helpers import shim_path

    spy = cmd_mox.spy("probe").passthrough()
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}probe", sys.executable)
    cmd_mox.replay()
    shim = shim_path(cmd_mox.environment, "probe")
    env = {**os.environ, "CMOX_IPC_TIMEOUT": ipc_timeout}

    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and shim path
        [str(shim), "-c", "import sys; sys.stdout.write('ok')"],
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "ok", "the real child's output was not delivered"
    assert spy.call_count == 1, (
        "the passthrough result was not reported within the IPC budget"
    )


def _run_fallback_shim(
    shim: object, shadow: Path, code: str
) -> subprocess.CompletedProcess[str]:
    """Run one shim with a slow-failing cuprum shadow and return the result."""
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and shim path
        [str(shim), "-c", code],
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, "CMOX_IPC_TIMEOUT": "0.8", "PYTHONPATH": str(shadow)},
    )


def test_real_passthrough_reports_with_a_slow_failing_import(
    cmd_mox: CmdMox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A slow failing Cuprum import reports the fallback child without leaking stderr.

    A real shim runs under a tight ``CMOX_IPC_TIMEOUT`` with a ``cuprum``
    package on ``PYTHONPATH`` that sleeps then raises ``ImportError``. The shim
    must import it (spending the time), fall back to ``subprocess.run``, run the
    child, and still report the result. The stderr assertions are exact for
    both a silent child and one that writes stderr, so the fallback's own
    observability must not leak onto the child's stderr.
    """
    from cmd_mox.unittests._env_helpers import shim_path

    shadow = tmp_path / "shadow"
    (shadow / "cuprum").mkdir(parents=True)
    (shadow / "cuprum" / "__init__.py").write_text(
        "import time\ntime.sleep(0.8)\nraise ImportError('slow broken cuprum')\n"
    )
    spy = cmd_mox.spy("probe").passthrough()
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}probe", sys.executable)
    cmd_mox.replay()
    shim = shim_path(cmd_mox.environment, "probe")

    silent = _run_fallback_shim(shim, shadow, "import sys; sys.stdout.write('ok')")
    loud = _run_fallback_shim(
        shim, shadow, "import sys; sys.stderr.write('boom'); sys.stdout.write('ok')"
    )

    assert silent.returncode == 0, silent.stderr
    assert silent.stdout == "ok", "the silent fallback child's output was lost"
    assert not silent.stderr, "fallback observability leaked onto a silent child"
    assert loud.returncode == 0, loud.stderr
    assert loud.stdout == "ok", "the loud fallback child's output was lost"
    assert loud.stderr == "boom", "the fallback altered the child's own stderr"
    assert spy.call_count == 2, "the fallback results were not reported"


def test_overlapping_passthrough_calls_use_their_own_ipc_budgets(
    cmd_mox: CmdMox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overlapping real passthrough calls each honour their own IPC budget.

    Two shims start on a shared barrier with different ``CMOX_IPC_TIMEOUT``
    values and a child that sleeps for part of the overlap window. Both must
    succeed and be recorded, which shows the tight shim's smaller budget did
    not starve its peer: each shim is a separate process that fixes its own
    deadline, so a shared deadline is not even constructible here — modifying
    one shim's budget cannot fail this test. What it proves is that a tight
    budget and a loose one run concurrently without interfering. The claim that
    one request's deadline is the original remainder, not a fresh budget, is
    proved with an injected clock in
    ``test_execute_invocation_shares_deadline_with_passthrough`` (see
    ``cmd_mox/unittests/test_shim_dispatch_deadline.py``); that test uses a
    single invocation, so it does not cover one call timing out while a peer
    succeeds. Neither test does, and this one cannot: the child execution
    timeout is a fixed 30 s, so exercising it would mean a 30 s wall-clock
    wait. That peer-asymmetry case is therefore not covered by a test on this
    path, rather than covered elsewhere.
    """
    import threading

    from cmd_mox.unittests._env_helpers import shim_path

    tight = cmd_mox.spy("tightcmd").passthrough()
    loose = cmd_mox.spy("loosecmd").passthrough()
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}tightcmd", sys.executable)
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}loosecmd", sys.executable)
    cmd_mox.replay()
    tight_shim = shim_path(cmd_mox.environment, "tightcmd")
    loose_shim = shim_path(cmd_mox.environment, "loosecmd")
    results: dict[str, subprocess.CompletedProcess[str]] = {}
    barrier = threading.Barrier(2)
    # Distinct IPC budgets: the tight shim keeps 2 s, the loose one 30 s. The
    # child sleeps 0.4 s, well inside both, so success proves both ran rather
    # than one aborting, while the differing budgets prove they are per-process.
    budgets = {"tight": "2.0", "loose": "30.0"}
    code = "import time; time.sleep(0.4); import sys; sys.stdout.write('ok')"

    def run(name: str, shim: object) -> None:
        """Start on the barrier, then run one shim with its own IPC budget."""
        barrier.wait(timeout=30)
        results[name] = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and shim path
            [str(shim), "-c", code],
            input="",
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env={**os.environ, "CMOX_IPC_TIMEOUT": budgets[name]},
        )

    threads = [
        threading.Thread(target=run, args=("tight", tight_shim)),
        threading.Thread(target=run, args=("loose", loose_shim)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "an overlapping passthrough call hung"

    assert results["tight"].returncode == 0, results["tight"].stderr
    assert results["loose"].returncode == 0, results["loose"].stderr
    assert results["tight"].stdout == "ok", "the tight call's output was wrong"
    assert results["loose"].stdout == "ok", "the loose call's output was wrong"
    assert tight.call_count == 1, "the tight overlapping call was not recorded"
    assert loose.call_count == 1, "the loose overlapping call was not recorded"


def test_child_outlives_default_report_budget(
    cmd_mox: CmdMox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful slow child delivers output but cannot report its result."""
    from cmd_mox.unittests._env_helpers import shim_path

    cmd_mox.spy("slowprobe").passthrough()
    monkeypatch.setenv(f"{CMOX_REAL_COMMAND_ENV_PREFIX}slowprobe", sys.executable)
    cmd_mox.replay()
    env = os.environ.copy()
    env.pop("CMOX_IPC_TIMEOUT", None)
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and shim path
        [
            str(shim_path(cmd_mox.environment, "slowprobe")),
            "-c",
            "import time; time.sleep(6); print('done')",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert result.stdout == "done\n", "the child must finish before reporting"
    assert result.returncode == 1, "a successful child cannot hide report failure"
    assert "IPC error: timed out reporting passthrough" in result.stderr, result.stderr
