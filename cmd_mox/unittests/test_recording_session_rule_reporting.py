"""Unit tests for rules reported by a ``RuleReportingScrubber``."""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ
from unittest import mock

import pytest

from cmd_mox.record.fixture import FixtureFile, RecordedInvocation
from cmd_mox.record.scrubber import RuleReportingScrubber, ScrubbingRule
from cmd_mox.record.session import RecordingSession
from cmd_mox.unittests.test_recording_session import (
    _make_invocation,
    _make_response,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


class _ReportingScrubber:
    """Scrubber double that reports the rules it applied to each recording."""

    def __init__(self, *rules: ScrubbingRule) -> None:
        """Report *rules* for every recording and redact stdout."""
        self.rules = list(rules)

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        """Return the scrubbed recording without exposing the rules."""
        return self.scrub_with_rules(recording)[0]

    def scrub_with_rules(
        self, recording: RecordedInvocation
    ) -> tuple[RecordedInvocation, tuple[ScrubbingRule, ...]]:
        """Redact stdout and return the snapshot of rules considered applied."""
        return dc.replace(recording, stdout="<redacted>\n"), tuple(self.rules)


class TestRecordingSessionRuleReporting:
    """Tests for rules reported through ``RuleReportingScrubber``."""

    def test_reporting_scrubber_rules_are_persisted_and_reload(
        self, tmp_path: Path
    ) -> None:
        """Reported rules survive finalize() and a load from disk."""
        rule = ScrubbingRule(
            pattern=r"token=\S+",
            replacement="token=<REDACTED>",
            applied_to=["args"],
            description="Command-line token",
        )
        path = tmp_path / "fixture.json"
        session = RecordingSession(path, scrubber=_ReportingScrubber(rule))
        session.start()
        session.record(_make_invocation(), _make_response())

        fixture = session.finalize()

        assert fixture.scrubbing_rules == [rule]
        assert FixtureFile.load(path).scrubbing_rules == [rule]

    def test_reported_rules_are_deduplicated_in_first_seen_order(
        self, tmp_path: Path
    ) -> None:
        """Equal rules appear once, in the order first reported."""
        first = ScrubbingRule(pattern="first", replacement="1")
        second = ScrubbingRule(pattern="second", replacement="2")
        third = ScrubbingRule(pattern="third", replacement="3")
        scrubber = _ReportingScrubber(first, second)
        session = RecordingSession(tmp_path / "fixture.json", scrubber=scrubber)
        session.start()

        session.record(_make_invocation(), _make_response())
        scrubber.rules = [third, second, first]
        session.record(_make_invocation(), _make_response())

        fixture = session.finalize()

        assert fixture.scrubbing_rules == [first, second, third]

    def test_plain_scrubber_persists_empty_rules(self, tmp_path: Path) -> None:
        """A scrubber without reporting leaves the rule list empty."""

        class _RedactStdout:
            """Scrubber double that redacts stdout and reports no rules."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return a copy of the recording with stdout redacted."""
                return dc.replace(recording, stdout="<redacted>")

        path = tmp_path / "fixture.json"
        session = RecordingSession(path, scrubber=_RedactStdout())
        session.start()
        session.record(_make_invocation(), _make_response())

        fixture = session.finalize()

        assert fixture.recordings[0].stdout == "<redacted>"
        assert fixture.scrubbing_rules == []
        assert FixtureFile.load(path).scrubbing_rules == []

    def test_failing_reporting_scrubber_discards_recording_and_rules(
        self, tmp_path: Path
    ) -> None:
        """A reporting scrubber that raises stores no rule or recording."""

        class _FailingScrubber:
            """Scrubber double that fails before reporting any rules."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Raise instead of returning a scrubbed recording."""
                msg = "scrub failed"
                raise RuntimeError(msg)

            def scrub_with_rules(
                self, recording: RecordedInvocation
            ) -> tuple[RecordedInvocation, tuple[ScrubbingRule, ...]]:
                """Raise instead of returning a scrubbed recording and rules."""
                msg = "scrub failed"
                raise RuntimeError(msg)

        session = RecordingSession(
            tmp_path / "fixture.json", scrubber=_FailingScrubber()
        )
        session.start()

        with pytest.raises(RuntimeError, match="scrub failed"):
            session.record(_make_invocation(), _make_response())

        fixture = session.finalize()

        assert fixture.recordings == []
        assert fixture.scrubbing_rules == []

    def test_failing_rule_iteration_stores_neither_recording_nor_rule(
        self, tmp_path: Path
    ) -> None:
        """A rule sequence that raises mid-iteration rolls back the whole call."""
        rule = ScrubbingRule(pattern="secret", replacement="[redacted]")

        class _FailingRuleIterable:
            """Iterable that yields one rule, then fails on the next item."""

            def __iter__(self) -> cabc.Iterator[ScrubbingRule]:
                """Yield one rule, then raise to simulate a failing sequence."""
                yield rule
                msg = "rule iteration failed"
                raise RuntimeError(msg)

        class _FailingSequenceScrubber:
            """Scrubber double returning a rule sequence that fails lazily."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return the recording unchanged."""
                return recording

            def scrub_with_rules(
                self, recording: RecordedInvocation
            ) -> tuple[RecordedInvocation, cabc.Sequence[ScrubbingRule]]:
                """Return the recording with a sequence that raises mid-iteration."""
                # The cast models a Sequence whose iteration is lazy and fails;
                # only iteration is exercised before the session commits.
                rules = typ.cast("cabc.Sequence[ScrubbingRule]", _FailingRuleIterable())
                return recording, rules

        session = RecordingSession(
            tmp_path / "fixture.json", scrubber=_FailingSequenceScrubber()
        )
        session.start()

        with pytest.raises(RuntimeError, match="rule iteration failed"):
            session.record(_make_invocation(), _make_response())

        assert session._recordings == []
        assert session._applied_rules == []
        fixture = session.finalize()
        assert fixture.recordings == []
        assert fixture.scrubbing_rules == []

    def test_rule_iteration_can_take_the_session_lock(self, tmp_path: Path) -> None:
        """The session iterates reported rules outside its state lock."""
        rule = ScrubbingRule(pattern="secret", replacement="[redacted]")
        holder: dict[str, RecordingSession] = {}

        class _ReentrantIterable:
            """Iterable that takes the session lock while being consumed."""

            def __iter__(self) -> cabc.Iterator[ScrubbingRule]:
                """Acquire the session lock, which would deadlock if held."""
                holder["session"].start()
                yield rule

        class _ReentrantScrubber:
            """Scrubber double returning a re-entrant rule sequence."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return the recording unchanged."""
                return recording

            def scrub_with_rules(
                self, recording: RecordedInvocation
            ) -> tuple[RecordedInvocation, cabc.Sequence[ScrubbingRule]]:
                """Return the recording with a lock-taking rule sequence."""
                rules = typ.cast("cabc.Sequence[ScrubbingRule]", _ReentrantIterable())
                return recording, rules

        session = RecordingSession(
            tmp_path / "fixture.json", scrubber=_ReentrantScrubber()
        )
        holder["session"] = session
        session.start()
        errors: list[Exception] = []

        def _record() -> None:
            """Record one invocation, capturing any failure."""
            try:
                session.record(_make_invocation(), _make_response())
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - surfaced by assertions
                errors.append(exc)

        thread = threading.Thread(target=_record, daemon=True)
        thread.start()
        thread.join(timeout=10)

        assert not thread.is_alive(), "rule iteration deadlocked on the session lock"
        assert errors == []
        assert session.finalize().scrubbing_rules == [rule]

    def test_rule_subclass_hooks_do_not_run_under_the_session_lock(
        self, tmp_path: Path
    ) -> None:
        """A reported subclass is normalized before the locked finalize copy."""
        holder: dict[str, RecordingSession] = {}

        @dc.dataclass(slots=True)
        class _ReentrantRule(ScrubbingRule):
            """Rule subclass that takes the session lock when constructed."""

            def __post_init__(self) -> None:
                """Acquire the session lock, which would deadlock if held."""
                holder["session"].start()

        class _SubclassReportingScrubber:
            """Scrubber double that reports a re-entrant rule subclass."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return the recording unchanged."""
                return recording

            def scrub_with_rules(
                self, recording: RecordedInvocation
            ) -> tuple[RecordedInvocation, tuple[ScrubbingRule, ...]]:
                """Construct and report the re-entrant subclass."""
                rule = _ReentrantRule(pattern="secret", replacement="[redacted]")
                return recording, (rule,)

        session = RecordingSession(
            tmp_path / "fixture.json", scrubber=_SubclassReportingScrubber()
        )
        holder["session"] = session
        session.start()
        saved_rules: list[ScrubbingRule] = []
        errors: list[Exception] = []

        def _record_and_finalize() -> None:
            """Record and finalize, capturing failures and saved rules."""
            try:
                session.record(_make_invocation(), _make_response())
                saved_rules.extend(session.finalize().scrubbing_rules)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - surfaced by assertions
                errors.append(exc)

        thread = threading.Thread(target=_record_and_finalize, daemon=True)
        thread.start()
        thread.join(timeout=10)

        assert not thread.is_alive(), (
            "rule subclass hook deadlocked on the session lock"
        )
        assert errors == []
        (saved,) = saved_rules
        assert type(saved) is ScrubbingRule
        assert saved == ScrubbingRule(pattern="secret", replacement="[redacted]")

    def test_mutating_reported_rule_after_recording_does_not_change_fixture(
        self, tmp_path: Path
    ) -> None:
        """The session keeps its own copy of every reported rule."""
        rule = ScrubbingRule(
            pattern="secret",
            replacement="[redacted]",
            applied_to=["stdout"],
        )
        scrubber = _ReportingScrubber(rule)
        session = RecordingSession(tmp_path / "fixture.json", scrubber=scrubber)
        session.start()
        session.record(_make_invocation(), _make_response())

        rule.pattern = "changed"
        rule.applied_to.append("stderr")
        scrubber.rules.clear()

        fixture = session.finalize()

        assert fixture.scrubbing_rules == [
            ScrubbingRule(
                pattern="secret",
                replacement="[redacted]",
                applied_to=["stdout"],
            )
        ]

    def test_rule_reporting_protocol_matches_reporting_scrubbers(self) -> None:
        """A scrubber offering both methods satisfies the reporting protocol."""
        assert isinstance(_ReportingScrubber(), RuleReportingScrubber)

    def test_rule_reporting_protocol_rejects_plain_scrubbers(self) -> None:
        """A scrubber with only ``scrub()`` does not satisfy the reporting protocol."""

        class _PlainScrubber:
            """Scrubber double with no rule-reporting method."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return the recording unchanged."""
                return recording

        assert not isinstance(_PlainScrubber(), RuleReportingScrubber)

    @pytest.mark.parametrize("mock_factory", [mock.Mock, mock.MagicMock])
    def test_unspecced_mock_scrubbers_stay_on_the_plain_scrub_path(
        self, tmp_path: Path, mock_factory: type[mock.Mock]
    ) -> None:
        """Auto-created mock attributes do not select the reporting path."""

        def _redact(recording: RecordedInvocation) -> RecordedInvocation:
            """Return a copy of the recording with stdout redacted."""
            return dc.replace(recording, stdout="<redacted>")

        scrubber = mock_factory()
        scrubber.scrub.side_effect = _redact

        path = tmp_path / "fixture.json"
        session = RecordingSession(path, scrubber=scrubber)
        session.start()
        session.record(_make_invocation(), _make_response())

        assert scrubber.scrub.call_count == 1
        assert scrubber.scrub_with_rules.call_count == 0
        fixture = session.finalize()
        assert fixture.recordings[0].stdout == "<redacted>"
        assert fixture.scrubbing_rules == []
