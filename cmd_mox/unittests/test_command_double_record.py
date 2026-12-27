"""Unit tests for CommandDouble.record() fluent API."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

import pytest

from cmd_mox.controller import CmdMox, Phase
from cmd_mox.record.session import RecordingSession

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cmd_mox.record.fixture import RecordedInvocation


class TestRecordFluentAPI:
    """Tests for the CommandDouble.record() fluent method."""

    def test_record_returns_self(self, tmp_path: Path) -> None:
        """record() returns the same CommandDouble instance for chaining."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough()
        result = spy.record(tmp_path / "fixture.json")
        assert result is spy

    @pytest.mark.parametrize("kind", ["spy", "stub", "mock"])
    def test_record_raises_without_passthrough(self, kind: str, tmp_path: Path) -> None:
        """record() raises ValueError when passthrough is not enabled."""
        mox = CmdMox()
        double = getattr(mox, kind)("git")
        with pytest.raises(
            ValueError, match=r"^record\(\) requires passthrough\(\); call it first$"
        ):
            double.record(tmp_path / "fixture.json")

    def test_record_raises_when_session_already_active(self, tmp_path: Path) -> None:
        """record() raises when a recording session is already attached."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough().record(tmp_path / "first.json")
        with pytest.raises(
            RuntimeError,
            match=r"^record\(\) already called; finalize the existing session first$",
        ):
            spy.record(tmp_path / "second.json")

    def test_record_creates_recording_session(self, tmp_path: Path) -> None:
        """record() creates a RecordingSession on the double."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough().record(tmp_path / "fixture.json")
        assert spy.recording_session is not None
        assert isinstance(spy.recording_session, RecordingSession)

    def test_record_starts_session_immediately(self, tmp_path: Path) -> None:
        """record() calls start() on the session so it is ready to record."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough().record(tmp_path / "fixture.json")
        session = spy.recording_session
        assert session is not None
        assert session.is_started is True

    def test_record_forwards_scrubber(self, tmp_path: Path) -> None:
        """record() passes the scrubber so recordings are scrubbed on persist."""
        from cmd_mox.ipc import Invocation, Response

        class _TestScrubber:
            """Scrubber double that replaces recorded stdout with a marker."""

            def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
                """Return a copy of *recording* with its stdout replaced."""
                return dc.replace(recording, stdout="<scrubbed>")

        mox = CmdMox()
        spy = (
            mox
            .spy("git")
            .passthrough()
            .record(
                tmp_path / "fixture.json",
                scrubber=_TestScrubber(),
            )
        )
        session = spy.recording_session
        assert session is not None
        session.record(
            Invocation(command="git", args=["status"], stdin="", env={}),
            Response(stdout="secret", stderr="", exit_code=0),
        )
        fixture = session.finalize()
        assert fixture.recordings[0].stdout == "<scrubbed>"

    def test_record_forwards_env_allowlist(self, tmp_path: Path) -> None:
        """record() passes env_allowlist so allowed keys appear in recordings."""
        from cmd_mox.ipc import Invocation, Response

        mox = CmdMox()
        spy = (
            mox
            .spy("git")
            .passthrough()
            .record(
                tmp_path / "fixture.json",
                env_allowlist=["MY_CUSTOM_KEY"],
            )
        )
        session = spy.recording_session
        assert session is not None
        session.record(
            Invocation(
                command="git",
                args=["status"],
                stdin="",
                env={
                    "MY_CUSTOM_KEY": "enabled",
                    "GIT_AUTHOR_NAME": "Tester",
                    "PATH": "/usr/bin",
                },
            ),
            Response(stdout="ok", stderr="", exit_code=0),
        )
        fixture = session.finalize()
        env = fixture.recordings[0].env_subset
        assert env["MY_CUSTOM_KEY"] == "enabled"
        assert "GIT_AUTHOR_NAME" in env

    def test_record_accepts_string_path(self, tmp_path: Path) -> None:
        """record() accepts a string path and converts it to Path."""
        mox = CmdMox()
        path_str = str(tmp_path / "fixture.json")
        spy = mox.spy("git").passthrough().record(path_str)
        session = spy.recording_session
        assert session is not None
        assert session.fixture_path == tmp_path / "fixture.json"


class TestHasRecordingSession:
    """Tests for the has_recording_session property."""

    def test_false_by_default(self) -> None:
        """has_recording_session is False when no session is attached."""
        mox = CmdMox()
        spy = mox.spy("git")
        assert spy.has_recording_session is False

    def test_true_after_record(self, tmp_path: Path) -> None:
        """has_recording_session is True after record() is called."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough().record(tmp_path / "fixture.json")
        assert spy.has_recording_session is True


class TestRecordingSessionProperty:
    """Tests for the recording_session read-only property."""

    def test_none_by_default(self) -> None:
        """recording_session is None when no session is attached."""
        mox = CmdMox()
        spy = mox.spy("git")
        assert spy.recording_session is None

    def test_returns_session_after_record(self, tmp_path: Path) -> None:
        """recording_session returns the RecordingSession after record()."""
        mox = CmdMox()
        spy = mox.spy("git").passthrough().record(tmp_path / "fixture.json")
        assert spy.recording_session is not None
        assert isinstance(spy.recording_session, RecordingSession)


class TestFinalizationOrder:
    """Tests that recording finalization follows double registration order."""

    @pytest.mark.requires_unix_sockets
    def test_finalizes_in_double_registration_order_through_verify(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """verify() finalizes in registration order after teardown completes."""
        mox = CmdMox(verify_on_exit=False)
        first = mox.spy("first")
        second = mox.spy("second")
        second.passthrough().record(tmp_path / "second.json")
        first.passthrough().record(tmp_path / "first.json")
        first_session = first.recording_session
        second_session = second.recording_session
        assert first_session is not None, "the first session should be attached"
        assert second_session is not None, "the second session should be attached"
        seen: list[RecordingSession] = []

        def record_finalize(self: RecordingSession) -> None:
            """Record the session and the teardown state at finalization."""
            seen.append(self)
            assert mox._server is None, "the server should be stopped first"
            assert not mox._entered, "the environment should be restored first"
            assert mox.phase is Phase.VERIFY, "the phase should advance first"

        monkeypatch.setattr(RecordingSession, "finalize", record_finalize)
        with mox:
            mox.replay()
            mox.verify()

        assert seen == [first_session, second_session], (
            "doubles finalize in registration order, not recording order"
        )
