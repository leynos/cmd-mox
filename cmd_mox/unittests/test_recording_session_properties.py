"""Property tests for RecordingSession command filtering and sequencing.

The filter has an independent oracle (case-folded equality) and the sequence
assignment has one too (append order), so both are stated as relations over
generated command lists rather than as a handful of examples.
"""

from __future__ import annotations

import string
import tempfile
import typing as typ
from pathlib import Path

import hypothesis.strategies as st
from hypothesis import given, settings

from cmd_mox.record.session import RecordingSession
from cmd_mox.unittests.test_recording_session import (
    _make_invocation,
    _make_response,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# Recording individual invocations is cheap, but the suite runs under xdist
# with file-backed temporary directories, so the default 200 ms deadline is
# noise rather than a signal.
_PROPERTY_SETTINGS = settings(deadline=None)

_COMMAND_ALPHABET = st.sampled_from([*string.ascii_letters, "-", "_", ".", "/"])

_FILTER_NAMES = st.text(alphabet=_COMMAND_ALPHABET, min_size=0, max_size=6)

_COMMANDS = st.text(alphabet=_COMMAND_ALPHABET, min_size=0, max_size=6)


def _record_all(
    filter_name: str,
    commands: cabc.Sequence[str],
) -> RecordingSession:
    """Record *commands* in one session backed by a throwaway directory."""
    with tempfile.TemporaryDirectory() as directory:
        session = RecordingSession(
            Path(directory) / "out.json", command_filter=filter_name
        )
        session.start()
        for command in commands:
            session.record(_make_invocation(command=command), _make_response())
    return session


@_PROPERTY_SETTINGS
@given(filter_name=_FILTER_NAMES, command=_COMMANDS)
def test_command_filter_matches_exactly_the_case_folded_name(
    filter_name: str,
    command: str,
) -> None:
    """A command is recorded exactly when it case-folds to the filter entry."""
    session = _record_all(filter_name, [command])

    expected = 1 if command.lower() == filter_name.lower() else 0
    assert len(session._recordings) == expected


@_PROPERTY_SETTINGS
@given(filter_name=_FILTER_NAMES, commands=st.lists(_COMMANDS, max_size=6))
def test_sequences_follow_append_order_of_matching_commands(
    filter_name: str,
    commands: list[str],
) -> None:
    """Recorded sequences are dense and ordered like the matching commands."""
    session = _record_all(filter_name, commands)

    recorded = session._recordings
    expected_commands = [
        command for command in commands if command.lower() == filter_name.lower()
    ]
    assert [recording.command for recording in recorded] == expected_commands
    assert [recording.sequence for recording in recorded] == list(
        range(len(expected_commands))
    )
