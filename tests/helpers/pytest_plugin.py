"""Helpers for pytest plugin tests.

The module builds the nested pytester probes used by
``cmd_mox/unittests/test_pytest_plugin.py`` and
``tests/test_pytest_plugin_bdd.py``. ``note_probe_conftest()``,
``note_probe_module()``, and ``dynamic_note_probe_module()`` generate the probe
project; ``NoteProbeRecord`` and ``read_note_probe()`` read the captured
exception type, notes, and teardown sections; ``NOTE_TEARDOWN_SECTION`` names
the report section those consumers assert.
"""

from __future__ import annotations

import dataclasses as dc
import json
import textwrap
from pathlib import Path

PARALLEL_SUITE_PATH = Path(__file__).with_name("data") / "parallel_suite.py"
NOTE_TEARDOWN_SECTION = "Captured cmd_mox verification teardown"


def load_parallel_suite() -> str:
    """Return the source for the parallel isolation pytest suite.

    Returns
    -------
    str
        The contents of the parallel isolation suite module.
    """
    return PARALLEL_SUITE_PATH.read_text()


@dc.dataclass(slots=True)
class ParallelRecord:
    """Representation of a recorded parallel test run."""

    label: str
    shim_dir: Path
    socket: Path
    worker: str
    cwd: Path
    package_origin: Path


def read_parallel_records(artifact_dir: Path) -> list[ParallelRecord]:
    """Return parsed records written by the parallel isolation suite.

    Returns
    -------
    list[ParallelRecord]
        The records parsed from each worker's artifact file.
    """
    records: list[ParallelRecord] = []
    for path in sorted(artifact_dir.glob("*.json")):
        payload = json.loads(path.read_text())
        records.append(
            ParallelRecord(
                label=payload["label"],
                shim_dir=Path(payload["shim_dir"]),
                socket=Path(payload["socket"]),
                worker=payload["worker"],
                cwd=Path(payload["cwd"]),
                package_origin=Path(payload["package_origin"]),
            )
        )
    return records


def note_probe_conftest(teardown_artifact: Path) -> str:
    """Return a conftest that records the call exception and teardown sections.

    Parameters
    ----------
    teardown_artifact:
        File receiving one JSON object after fixture teardown.

    Returns
    -------
    str
        Conftest source for a nested pytest project.
    """
    return textwrap.dedent(
        f"""
        import json
        from pathlib import Path

        import pytest

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        TEARDOWN_ARTIFACT = Path({str(teardown_artifact)!r})
        CALL_EXCEPTION = None

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(item, call):
            global CALL_EXCEPTION
            outcome = yield
            report = outcome.get_result()
            if report.when == "call" and call.excinfo is not None:
                CALL_EXCEPTION = call.excinfo.value

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_logreport(report):
            yield
            if report.when == "teardown" and CALL_EXCEPTION is not None:
                TEARDOWN_ARTIFACT.write_text(
                    json.dumps(
                        {{
                            "type": type(CALL_EXCEPTION).__name__,
                            "notes": list(
                                getattr(CALL_EXCEPTION, "__notes__", [])
                            ),
                            "sections": [
                                list(section) for section in report.sections
                            ],
                        }}
                    )
                )
        """
    )


def note_probe_module() -> str:
    """Return a failing module that uses the static ``cmd_mox`` fixture."""
    return textwrap.dedent(
        """
        def test_body_failure(cmd_mox):
            cmd_mox.mock("late").returns(stdout="ok")
            assert False, "body boom"
        """
    )


def dynamic_note_probe_module() -> str:
    """Return a failing module that requests ``cmd_mox`` dynamically."""
    return textwrap.dedent(
        """
        def test_body_failure(request):
            mox = request.getfixturevalue("cmd_mox")
            mox.mock("late").returns(stdout="ok")
            assert False, "body boom"
        """
    )


@dc.dataclass(slots=True)
class NoteProbeRecord:
    """Captured call exception type, notes, and teardown sections."""

    type: str
    notes: list[str]
    sections: dict[str, str]


def read_note_probe(artifact: Path) -> NoteProbeRecord:
    """Return the captured note-probe artifact.

    Parameters
    ----------
    artifact:
        JSON file written by :func:`note_probe_conftest`.

    Returns
    -------
    NoteProbeRecord
        The captured exception type, notes, and named teardown sections.
    """
    payload = json.loads(artifact.read_text())
    return NoteProbeRecord(
        type=payload["type"],
        notes=payload["notes"],
        sections=dict(payload["sections"]),
    )


__all__ = [
    "NOTE_TEARDOWN_SECTION",
    "NoteProbeRecord",
    "ParallelRecord",
    "dynamic_note_probe_module",
    "load_parallel_suite",
    "note_probe_conftest",
    "note_probe_module",
    "read_note_probe",
    "read_parallel_records",
]
