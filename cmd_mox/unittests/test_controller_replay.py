"""Unit tests for controller replay integration in ``_make_response()``."""

from __future__ import annotations

import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from cmd_mox.controller import CmdMox
from cmd_mox.domain import REDACTED_VALUE
from cmd_mox.errors import UnexpectedCommandError, VerificationError
from cmd_mox.ipc import Invocation, Response
from cmd_mox.record.fixture import RecordedInvocation
from cmd_mox.record.replay import ReplaySession
from cmd_mox.test_doubles import CommandDouble
from cmd_mox.unittests._replay_helpers import write_fixture_file
from tests.helpers.fixtures import write_minimal_replay_fixture

if typ.TYPE_CHECKING:
    from pathlib import Path

    from syrupy.assertion import SnapshotAssertion


def _recording(command: str, args: list[str], stdout: str) -> RecordedInvocation:
    """Build a single recorded invocation for controller tests.

    Returns
    -------
    RecordedInvocation
        A recording with the fixed controller-test timestamp.
    """
    return RecordedInvocation(
        sequence=0,
        command=command,
        args=args,
        stdin="",
        env_subset={},
        stdout=stdout,
        stderr="",
        exit_code=0,
        timestamp="2026-01-15T10:30:00+00:00",
        duration_ms=0,
    )


@dc.dataclass(slots=True, frozen=True)
class ReplayRecordedExpectation:
    """Expected state after a replay-backed invocation."""

    spy: CommandDouble
    invocation: Invocation
    response: Response
    expected_stdout: str


def _assert_replay_recorded(
    mox: CmdMox, expectation: ReplayRecordedExpectation
) -> None:
    """Assert a dispatched invocation was answered and recorded.

    Parameters
    ----------
    mox : CmdMox
        Controller whose journal should hold the invocation.
    expectation : ReplayRecordedExpectation
        Expected response, spy, invocation, and standard output.
    """
    assert expectation.response.stdout == expectation.expected_stdout, (
        f"expected stdout {expectation.expected_stdout!r}, got "
        f"{expectation.response.stdout!r}"
    )
    assert expectation.spy.invocations == [expectation.invocation], (
        f"spy recorded {expectation.spy.invocations!r}, expected "
        f"[{expectation.invocation!r}]"
    )
    assert list(mox.journal) == [expectation.invocation], (
        f"journal holds {list(mox.journal)!r}, expected [{expectation.invocation!r}]"
    )


def _handle_replay_match(
    mox: CmdMox,
    fixture_path: Path,
    *,
    expectation_env: dict[str, str] | None = None,
) -> ReplayRecordedExpectation:
    """Dispatch a replay-matched ``git status`` invocation through *mox*.

    Returns
    -------
    ReplayRecordedExpectation
        The spy, invocation, response, and expected stdout for assertion.
    """
    spy = mox.spy("git")
    if expectation_env is not None:
        spy = spy.with_env(expectation_env)
    spy = spy.replay(fixture_path)
    invocation = Invocation(
        command="git",
        args=["status"],
        stdin="",
        env={},
    )
    response = mox._handle_invocation(invocation)
    return ReplayRecordedExpectation(
        spy=spy,
        invocation=invocation,
        response=response,
        expected_stdout="ok\n",
    )


def _create_dynamic_replay_spy(
    mox: CmdMox,
    fixture_path: Path,
    *,
    strict: bool,
) -> tuple[CommandDouble, list[Invocation]]:
    """Create a dynamic replay spy and its recorded handler calls.

    Returns
    -------
    tuple[CommandDouble, list[Invocation]]
        The configured spy and the list its handler appends invocations to.
    """
    handler_calls: list[Invocation] = []

    def handler(invocation: Invocation) -> Response:
        """Record each invocation and return a fixed replay response."""
        handler_calls.append(invocation)
        return Response(stdout="handler", stderr="", exit_code=0)

    spy = mox.spy("git").runs(handler).replay(fixture_path, strict=strict)
    return spy, handler_calls


def _handle_fuzzy_replay_mismatch(
    mox: CmdMox,
    spy: CommandDouble,
    *,
    expected_stdout: str,
) -> ReplayRecordedExpectation:
    """Dispatch an unmatched fuzzy replay invocation through *mox*."""
    invocation = Invocation(command="git", args=["commit"], stdin="", env={})
    response = mox._handle_invocation(invocation)
    return ReplayRecordedExpectation(
        spy=spy,
        invocation=invocation,
        response=response,
        expected_stdout=expected_stdout,
    )


class TestControllerReplayIntegration:
    """Replay-backed controller dispatch should use fixture responses."""

    def test_replay_match_uses_fixture_response_before_static_fallback(
        self, tmp_path: Path
    ) -> None:
        """A replay match should win over a spy's configured static response."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = mox.spy("git").returns(stdout="fallback").replay(fixture_path)
        invocation = Invocation(command="git", args=["status"], stdin="", env={})

        response = mox._make_response(invocation)

        assert response.stdout == "ok\n"
        assert invocation.stdout == "ok\n"
        assert spy.invocations == [invocation]

    def test_replay_match_bypasses_dynamic_handler(self, tmp_path: Path) -> None:
        """A replay match should not call the spy's dynamic handler."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        _spy, handler_calls = _create_dynamic_replay_spy(mox, fixture_path, strict=True)
        invocation = Invocation(command="git", args=["status"], stdin="", env={})

        response = mox._make_response(invocation)

        assert response.stdout == "ok\n"
        assert handler_calls == []

    def test_replay_match_applies_expectation_env_to_invocation_and_response(
        self, tmp_path: Path
    ) -> None:
        """Replay matches should still apply expectation env semantics."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        expectation = _handle_replay_match(
            mox,
            fixture_path,
            expectation_env={"EXPECT_ENV": "VALUE"},
        )

        _assert_replay_recorded(mox, expectation)
        assert expectation.response.env["EXPECT_ENV"] == "VALUE"
        assert expectation.invocation.env["EXPECT_ENV"] == "VALUE"

    def test_replay_match_rejects_conflicting_expectation_env(
        self, tmp_path: Path
    ) -> None:
        """Replay matches should reject conflicting invocation environment."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = mox.spy("git").with_env({"EXPECT_ENV": "VALUE"}).replay(fixture_path)
        invocation = Invocation(
            command="git",
            args=["status"],
            stdin="",
            env={"EXPECT_ENV": "DIFF"},
        )

        with pytest.raises(UnexpectedCommandError, match="conflicting environment"):
            mox._handle_invocation(invocation)

        assert spy.invocations == []
        assert len(mox.journal) == 0

    def test_replay_match_masks_conflicting_secret_env(self, tmp_path: Path) -> None:
        """The replay path propagates the masked conflict message."""
        key = "API_TOKEN"
        provided_value = "invocation-secret"
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        mox.spy("git").with_env({key: "expected-secret"}).replay(fixture_path)
        invocation = Invocation(
            command="git",
            args=["status"],
            stdin="",
            env={key: provided_value},
        )

        with pytest.raises(
            UnexpectedCommandError, match="conflicting environment"
        ) as exc:
            mox._handle_invocation(invocation)

        message = str(exc.value)
        assert f"{key}='{REDACTED_VALUE}'" in message, (
            "Sensitive conflict was not masked"
        )
        assert provided_value not in message, "Invocation value leaked into the message"

    def test_handle_invocation_records_replay_match_in_spy_and_journal(
        self, tmp_path: Path
    ) -> None:
        """Replay-backed responses should still update spy history and journal."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        expectation = _handle_replay_match(mox, fixture_path)

        _assert_replay_recorded(mox, expectation)
        assert expectation.spy.call_count == 1

    def test_replay_match_honours_recording_rule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A replay match appends history only when the double records calls."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)

        with monkeypatch.context() as patch:
            patch.setattr(CommandDouble, "is_recording", property(lambda _self: False))
            expectation = _handle_replay_match(mox, fixture_path)

        assert expectation.response.stdout == "ok\n"
        assert expectation.spy.invocations == []
        assert list(mox.journal) == [expectation.invocation]
        assert expectation.spy.replay_session is not None
        assert expectation.spy.replay_session.consumed_count == 1

    def test_strict_replay_mismatch_raises_without_recording(
        self, tmp_path: Path
    ) -> None:
        """Strict replay should fail immediately when no fixture entry matches."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = mox.spy("git").returns(stdout="fallback").replay(fixture_path)
        invocation = Invocation(command="git", args=["commit"], stdin="", env={})

        with pytest.raises(UnexpectedCommandError, match="No fixture recording"):
            mox._handle_invocation(invocation)

        assert spy.invocations == []
        assert len(mox.journal) == 0

    def test_strict_replay_mismatch_redacts_sensitive_arguments(
        self, tmp_path: Path
    ) -> None:
        """A strict miss renders the rejected call without its credential."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        mox.spy("git").replay(fixture_path)
        invocation = Invocation(
            command="git", args=["--token", "replay-secret"], stdin="", env={}
        )

        with pytest.raises(UnexpectedCommandError) as excinfo:
            mox._handle_invocation(invocation)

        message = str(excinfo.value)
        assert "replay-secret" not in message, "the rejected argument leaked"
        assert f"git --token {REDACTED_VALUE}" in message, (
            "the miss must keep the command and mask the argument value"
        )

    def test_fuzzy_replay_mismatch_falls_back_to_spy_response(
        self, tmp_path: Path
    ) -> None:
        """Fuzzy replay should fall back to the spy response when no match exists."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = (
            mox.spy("git").returns(stdout="fallback").replay(fixture_path, strict=False)
        )
        expectation = _handle_fuzzy_replay_mismatch(
            mox, spy, expected_stdout="fallback"
        )
        _assert_replay_recorded(mox, expectation)

    def test_fuzzy_replay_mismatch_honours_recording_rule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fuzzy fallback appends history only when the double records calls."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = (
            mox.spy("git").returns(stdout="fallback").replay(fixture_path, strict=False)
        )

        with monkeypatch.context() as patch:
            patch.setattr(CommandDouble, "is_recording", property(lambda _self: False))
            expectation = _handle_fuzzy_replay_mismatch(
                mox, spy, expected_stdout="fallback"
            )

        assert expectation.response.stdout == "fallback"
        assert spy.invocations == []
        assert list(mox.journal) == [expectation.invocation]
        assert spy.replay_session is not None
        assert spy.replay_session.consumed_count == 0

    def test_fuzzy_replay_mismatch_falls_back_to_dynamic_handler(
        self, tmp_path: Path
    ) -> None:
        """Fuzzy replay should fall back to the spy handler when no match exists."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy, handler_calls = _create_dynamic_replay_spy(mox, fixture_path, strict=False)
        expectation = _handle_fuzzy_replay_mismatch(mox, spy, expected_stdout="handler")

        assert handler_calls == [expectation.invocation]
        _assert_replay_recorded(mox, expectation)


class TestControllerReplayVerification:
    """Replay-backed controller verification should enforce fixture consumption."""

    def test_verify_raises_when_replay_fixture_has_unconsumed_recordings(
        self, tmp_path: Path
    ) -> None:
        """Controller verification should fail when replay entries remain unused."""
        mox = CmdMox()
        fixture_path = write_fixture_file(
            tmp_path,
            [
                RecordedInvocation(
                    sequence=0,
                    command="git",
                    args=["status"],
                    stdin="",
                    env_subset={},
                    stdout="ok\n",
                    stderr="",
                    exit_code=0,
                    timestamp=dt.datetime.now(dt.UTC).isoformat(),
                    duration_ms=0,
                ),
                RecordedInvocation(
                    sequence=1,
                    command="git",
                    args=["commit"],
                    stdin="",
                    env_subset={},
                    stdout="committed\n",
                    stderr="",
                    exit_code=0,
                    timestamp=dt.datetime.now(dt.UTC).isoformat(),
                    duration_ms=1,
                ),
            ],
        )
        mox.spy("git").replay(fixture_path)
        invocation = Invocation(command="git", args=["status"], stdin="", env={})

        with mox:
            mox.replay()
            mox._handle_invocation(invocation)
            with pytest.raises(
                VerificationError,
                match="Not all fixture recordings were consumed during replay",
            ):
                mox.verify()

    def test_verify_passes_when_replay_fixture_is_fully_consumed(
        self, tmp_path: Path
    ) -> None:
        """Controller verification should succeed once all replay entries are used."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        mox.spy("git").replay(fixture_path)
        invocation = Invocation(command="git", args=["status"], stdin="", env={})

        with mox:
            mox.replay()
            mox._handle_invocation(invocation)
            mox.verify()

    def test_verify_skips_unconsumed_check_when_replay_allows_unmatched(
        self, tmp_path: Path
    ) -> None:
        """Controllers should respect direct ReplaySession allow_unmatched opt-out."""
        mox = CmdMox()
        spy = mox.spy("git")
        fixture_path = write_minimal_replay_fixture(tmp_path)
        replay_session = ReplaySession(fixture_path, allow_unmatched=True)
        replay_session.load()
        # The fluent API does not expose allow_unmatched; inject the direct
        # session to assert controller verification honours the lower-level opt-out.
        spy._replay_session = replay_session

        with mox:
            mox.replay()
            mox.verify()


class TestControllerReplayExhaustion:
    """Exhaustion behaviour for replay-backed controller dispatch."""

    def test_strict_exhaustion_raises_with_the_invocation_text(
        self, tmp_path: Path, snapshot: SnapshotAssertion
    ) -> None:
        """A strict miss after the fixture is consumed names the invocation."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        mox.spy("git").replay(fixture_path)
        invocation = Invocation(command="git", args=["status"], stdin="", env={})

        assert mox._make_response(invocation).stdout == "ok\n"
        with pytest.raises(UnexpectedCommandError) as excinfo:
            mox._make_response(invocation)

        assert str(excinfo.value) == snapshot

    def test_fuzzy_exhaustion_falls_back_and_records_each_invocation_once(
        self, tmp_path: Path
    ) -> None:
        """A fuzzy miss after exhaustion falls back without double-recording."""
        mox = CmdMox()
        fixture_path = write_minimal_replay_fixture(tmp_path)
        spy = (
            mox.spy("git").returns(stdout="fallback").replay(fixture_path, strict=False)
        )
        first = Invocation(command="git", args=["status"], stdin="", env={})
        second = Invocation(command="git", args=["status"], stdin="", env={})

        assert mox._handle_invocation(first).stdout == "ok\n"
        assert mox._handle_invocation(second).stdout == "fallback"

        assert spy.invocations == [first, second]
        assert list(mox.journal) == [first, second]
        assert list(mox.journal).count(second) == 1


class TestControllerReplayIndependence:
    """Several replay-backed doubles keep separate consumption state."""

    def test_two_doubles_keep_independent_consumption(self, tmp_path: Path) -> None:
        """Consuming one double's fixture leaves the other untouched."""
        mox = CmdMox()
        git_fixture = write_minimal_replay_fixture(tmp_path, filename="git.json")
        curl_fixture = write_fixture_file(
            tmp_path,
            [_recording("curl", ["example.com"], "page\n")],
            filename="curl.json",
        )
        git_spy = mox.spy("git").replay(git_fixture)
        curl_spy = mox.spy("curl").replay(curl_fixture)

        assert (
            mox._handle_invocation(Invocation("git", ["status"], "", {})).stdout
            == "ok\n"
        )

        assert git_spy.replay_session is not None
        assert curl_spy.replay_session is not None
        assert git_spy.replay_session.is_consumed(0)
        assert not curl_spy.replay_session.is_consumed(0)

        assert (
            mox._handle_invocation(Invocation("curl", ["example.com"], "", {})).stdout
            == "page\n"
        )
        assert curl_spy.replay_session.is_consumed(0)

    def test_verify_reports_the_first_registered_double(self, tmp_path: Path) -> None:
        """Verification stops at the first double with unused recordings."""
        mox = CmdMox()
        first_fixture = write_fixture_file(
            tmp_path,
            [_recording("first-cmd", ["go"], "one\n")],
            filename="first.json",
        )
        second_fixture = write_fixture_file(
            tmp_path,
            [_recording("second-cmd", ["go"], "two\n")],
            filename="second.json",
        )
        mox.spy("first-cmd").replay(first_fixture)
        mox.spy("second-cmd").replay(second_fixture)

        with mox:
            mox.replay()
            with pytest.raises(VerificationError) as excinfo:
                mox.verify()

        message = str(excinfo.value)
        assert "first-cmd" in message, "the first registered double was not reported"
        assert "second-cmd" not in message, "verification must stop at the first double"
