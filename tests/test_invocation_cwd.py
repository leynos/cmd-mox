"""Exercise working-directory capture at the real shim boundary."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import typing as typ

import pytest

from cmd_mox import CmdMox, Invocation
from cmd_mox.ipc.wire import WireFormatError, decode_invocation, invocation_to_payload
from cmd_mox.record import FixtureFile

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_invocation_cwd_wire_compatibility() -> None:
    """Older peers omit cwd and new peers reject a non-string path."""
    payload = invocation_to_payload(Invocation("tool", [], "", {}))
    assert "cwd" not in payload, "legacy invocations must omit the new field"
    assert decode_invocation(payload).cwd is None, "absent cwd must remain unknown"
    with pytest.raises(WireFormatError, match="cwd"):
        decode_invocation({**payload, "cwd": 42})


def test_shim_reports_child_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mocks, passthrough and replay observe the caller's own working directory."""
    fixture = tmp_path / "probe.json"
    monkeypatch.setenv("CMOX_REAL_COMMAND_probe", sys.executable)
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()

    def launch(directory: Path) -> str:
        """Look up the current shim on PATH and run it from a different cwd."""
        shim = shutil.which("probe")
        assert shim is not None, "probe shim is missing"
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - resolved test shim
            [shim, "-c", "print('real')"],
            cwd=directory,
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=20,
            check=True,
        )
        return result.stdout.strip()

    with CmdMox() as mox:
        mox.mock("probe").runs(lambda call: (call.cwd or "", "", 0))
        mox.replay()
        assert launch(first) == os.fspath(first.resolve()), "handler saw the wrong cwd"
        assert mox.journal[0].cwd == str(first.resolve()), "mock lost the child cwd"

    with CmdMox() as mox:
        mox.spy("probe").passthrough().record(fixture)
        mox.replay()
        assert launch(first) == "real", "passthrough did not run"
        assert mox.journal[0].cwd == str(first.resolve()), "spy lost the child cwd"

    (recording,) = FixtureFile.load(fixture).recordings
    assert recording.cwd == str(first.resolve()), "fixture lost the original cwd"
    with CmdMox() as mox:
        mox.spy("probe").replay(fixture)
        mox.replay()
        assert launch(second) == "real", "cwd must not affect replay matching"
        assert mox.journal[0].cwd == str(second.resolve()), "replay reused recorded cwd"
