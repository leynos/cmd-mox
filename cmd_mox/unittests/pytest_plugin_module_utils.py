"""Utilities for synthetic pytest modules and pytester projects.

The module builds the generated test-module bodies and ``LifecyclePhase``
markers used by the plugin tests, and provides the mutation-only
``write_mutmut_pytester_config`` helper. That helper writes a ``[mutmut]``
``source_paths`` ``setup.cfg`` into a pytester project, and only when
``MUTANT_UNDER_TEST`` is set, so a nested subprocess can import the mutated
package. Its consumers are ``cmd_mox/unittests/test_pytest_plugin.py`` and
``cmd_mox/unittests/test_pytest_plugin_module_utils_unit.py``.
"""

from __future__ import annotations

import enum
import os
import textwrap
from pathlib import Path


def write_mutmut_pytester_config(directory: Path) -> None:
    """Write the mutmut source path a nested pytest subprocess imports.

    Mutmut rewrites every mutated module to read its configuration from the
    process working directory when the module is imported. A pytester
    subprocess runs from its temporary project, where no pyproject.toml
    exists, so name the mutable source beside it. Pytest ignores the
    ``[mutmut]`` section, and nothing is written unless ``MUTANT_UNDER_TEST``
    is set.

    Parameters
    ----------
    directory : pathlib.Path
        Temporary project directory that receives the configuration file.
    """
    if "MUTANT_UNDER_TEST" not in os.environ:
        return
    package_root = Path(__file__).resolve().parents[2]
    source_path = str(package_root / "cmd_mox").replace("%", "%%")
    (directory / "setup.cfg").write_text(
        f"[mutmut]\nsource_paths = {source_path}\n",
        encoding="utf-8",
    )


class LifecyclePhase(enum.StrEnum):
    """Lifecycle phase markers for generated pytest modules."""

    RECORD = "RECORD"
    REPLAY = "REPLAY"
    AUTO_FAIL = "AUTO_FAIL"


_UNKNOWN_PHASE_ERR = "Unknown phase: {phase}"

_TEST_BODIES: dict[LifecyclePhase, str] = {
    LifecyclePhase.RECORD: """
        assert cmd_mox.phase is Phase.RECORD
        cmd_mox.stub("tool").returns(stdout="ok")
        cmd_mox.replay()
        res = run_subprocess([str(_shim_cmd_path(cmd_mox, "tool"))])
        assert res.stdout.strip() == "ok"
        cmd_mox.verify()
    """,
    LifecyclePhase.REPLAY: """
        assert cmd_mox.phase is Phase.REPLAY
        cmd_mox.stub("tool").returns(stdout="ok")
        res = run_subprocess([str(_shim_cmd_path(cmd_mox, "tool"))])
        assert res.stdout.strip() == "ok"
    """,
    LifecyclePhase.AUTO_FAIL: """
        assert cmd_mox.phase is Phase.REPLAY
        cmd_mox.mock("never-called").returns(stdout="nope")
    """,
}


def _format_block(block: str, *, indent: int = 0) -> str:
    """Return a dedented block optionally indented by ``indent`` spaces.

    Returns
    -------
    str
        The dedented block, indented by ``indent`` spaces if requested.
    """
    normalized = textwrap.dedent(block).strip("\n")
    if not normalized:
        return ""

    normalized = f"{normalized}\n"
    if indent:
        normalized = textwrap.indent(normalized, " " * indent)
    return normalized


def _build_module_prefix(*, include_subprocess_helper: bool) -> str:
    """Compose the module header and optional shim helper.

    Returns
    -------
    str
        The generated module preamble, including imports and shim helpers.
    """
    header_lines = [
        "import pytest",
        "from cmd_mox.controller import Phase",
    ]
    if include_subprocess_helper:
        header_lines.extend([
            "from cmd_mox.unittests._env_helpers import shim_path",
            "from cmd_mox.unittests.conftest import run_subprocess",
        ])
    header_lines.append('pytest_plugins = ("cmd_mox.pytest_plugin",)')

    prefix = "\n".join(header_lines) + "\n\n"
    if include_subprocess_helper:
        # Resolve the launcher through the shared rule so the generated module
        # also works where Windows uses ``.cmd`` batch launchers.
        prefix += _format_block(
            """\
            def _shim_cmd_path(mox, name):
                return shim_path(mox.environment, name)
            """
        )
        prefix += "\n"

    return prefix


def generate_lifecycle_test_module(
    decorator: str,
    expected_phase: LifecyclePhase | str,
    *,
    expect_auto_fail: bool,
) -> str:
    """Return a synthetic pytest module tuned to a lifecycle scenario.

    ``decorator`` is emitted verbatim (when provided) immediately above the
    generated test so callers can inject parametrization or marks without
    needing to post-process the module text. Setting ``expect_auto_fail`` to
    ``True`` swaps the REPLAY test body for the auto-fail variant and omits the
    subprocess shim helpers; this mirrors how the plugin behaves when a
    lifecycle override expects failure. Passing ``expected_phase`` as
    :class:`LifecyclePhase.AUTO_FAIL` has the same effect regardless of
    ``expect_auto_fail``,
    allowing callers to assert the pure auto-fail module layout.

    Returns
    -------
    str
        A complete pytest module implementing the selected lifecycle scenario.

    Raises
    ------
    ValueError
        If ``expected_phase`` does not name a known lifecycle phase.
    """
    try:
        normalized_phase = LifecyclePhase(expected_phase)
    except ValueError as exc:
        raise ValueError(_UNKNOWN_PHASE_ERR.format(phase=expected_phase)) from exc

    body_key = (
        LifecyclePhase.AUTO_FAIL
        if normalized_phase is LifecyclePhase.REPLAY and expect_auto_fail
        else normalized_phase
    )

    uses_subprocess_helper = body_key is not LifecyclePhase.AUTO_FAIL
    module = _build_module_prefix(include_subprocess_helper=uses_subprocess_helper)

    decorator_block = _format_block(decorator) if decorator else ""
    body_block = _format_block(_TEST_BODIES[body_key], indent=4)

    module += f"{decorator_block}def test_case(cmd_mox):\n"
    module += body_block

    return module


__all__ = ["LifecyclePhase", "generate_lifecycle_test_module"]
