"""Shared test fixture utilities for creating replay fixtures."""

from __future__ import annotations

import typing as typ

from cmd_mox.unittests._replay_helpers import (
    make_recorded_invocation,
    write_fixture_file,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


def write_minimal_replay_fixture(
    tmp_path: Path, filename: str = "fixture.json"
) -> Path:
    r"""Write a minimal valid replay fixture and return its path.

    This helper creates a fixture containing a single recorded invocation
    of ``git status`` that returns ``ok\n`` on stdout. It is intended for
    tests that need a valid fixture file but don't care about the specific
    command or response.

    Parameters
    ----------
    tmp_path:
        Temporary directory path (typically from pytest's tmp_path fixture).
    filename:
        Name for the fixture file. Defaults to ``"fixture.json"``.

    Returns
    -------
    Path
        The full path to the created fixture file.
    """
    return write_fixture_file(tmp_path, [make_recorded_invocation()], filename)
