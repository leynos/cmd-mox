"""Property tests for the reported-rule merge in ``RecordingSession``.

The merge is an order-sensitive, value-deduplicating fold over batches of rules
reported by successive ``record()`` calls.  An independent oracle recomputes
the expected first-seen sequence, so the property covers arbitrary batch
shapes, duplicates, empty reports, and repeated rules across calls.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import hypothesis.strategies as st
from hypothesis import given, settings

from cmd_mox.record.fixture import FixtureFile, RecordedInvocation
from cmd_mox.record.scrubber import ScrubbingRule
from cmd_mox.record.session import RecordingSession
from cmd_mox.unittests.test_recording_session import (
    _make_invocation,
    _make_response,
)

# File-backed temporary directories make the default deadline noise.
_PROPERTY_SETTINGS = settings(deadline=None)

_TEXT = st.text(alphabet="abcXYZ012-", max_size=4)

_RULES = st.builds(
    ScrubbingRule,
    pattern=_TEXT,
    replacement=_TEXT,
    applied_to=st.lists(st.sampled_from(["env", "stdout", "stderr"]), max_size=2),
    description=_TEXT,
)

_RULE_BATCHES = st.lists(st.lists(_RULES, max_size=3), max_size=4)


class _BatchReportingScrubber:
    """Reporting scrubber that reports the batch assigned for the next call."""

    def __init__(self) -> None:
        """Start with an empty report."""
        self.batch: tuple[ScrubbingRule, ...] = ()

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        """Return the scrubbed recording without exposing the batch."""
        return self.scrub_with_rules(recording)[0]

    def scrub_with_rules(
        self, recording: RecordedInvocation
    ) -> tuple[RecordedInvocation, tuple[ScrubbingRule, ...]]:
        """Return the recording and the current batch of rules."""
        return recording, self.batch


def _first_seen(rules: list[ScrubbingRule]) -> list[ScrubbingRule]:
    """Return *rules* with duplicates removed, keeping the first occurrence."""
    merged: list[ScrubbingRule] = []
    for rule in rules:
        if rule not in merged:
            merged.append(rule)
    return merged


@_PROPERTY_SETTINGS
@given(batches=_RULE_BATCHES)
def test_reported_rules_persist_as_the_first_seen_deduplicated_sequence(
    batches: list[list[ScrubbingRule]],
) -> None:
    """finalize() persists exactly the first-seen deduplicated reported rules."""
    scrubber = _BatchReportingScrubber()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "out.json"
        session = RecordingSession(path, scrubber=scrubber)
        session.start()
        reported: list[ScrubbingRule] = []
        for batch in batches:
            scrubber.batch = tuple(batch)
            reported.extend(batch)
            session.record(_make_invocation(), _make_response())

        fixture = session.finalize()
        loaded = FixtureFile.load(path)

    expected = _first_seen(reported)
    assert fixture.scrubbing_rules == expected
    assert loaded.scrubbing_rules == expected
    assert all(type(rule) is ScrubbingRule for rule in fixture.scrubbing_rules)
