"""Step definitions for replay session BDD scenarios."""

from __future__ import annotations

import dataclasses as dc
import json
import typing as typ

import pytest
from pytest_bdd import given, parsers, then, when

from cmd_mox.errors import VerificationError
from cmd_mox.ipc import Invocation, Response
from cmd_mox.record.fixture import FixtureFile, FixtureMetadata, RecordedInvocation
from cmd_mox.record.replay import ReplaySession

if typ.TYPE_CHECKING:
    from pathlib import Path


@dc.dataclass(slots=True)
class RecordingSpec:
    """Optional overrides for building a RecordedInvocation."""

    sequence: int = 0
    stdin: str = ""
    env_subset: dict[str, str] = dc.field(default_factory=dict)


def _build_recording(
    command: str,
    args: list[str],
    spec: RecordingSpec | None = None,
) -> RecordedInvocation:
    """Build a RecordedInvocation with sensible defaults.

    Returns
    -------
    RecordedInvocation
        A recording for *command* with the supplied or default overrides.
    """
    s = spec or RecordingSpec()
    return RecordedInvocation(
        sequence=s.sequence,
        command=command,
        args=args,
        stdin=s.stdin,
        env_subset=s.env_subset,
        stdout="ok\n",
        stderr="",
        exit_code=0,
        timestamp="2026-01-15T10:30:00+00:00",
        duration_ms=0,
    )


def _save_fixture(
    tmp_path: Path,
    recordings: list[RecordedInvocation],
) -> Path:
    """Persist a fixture file and return its path.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    fixture = FixtureFile(
        version=FixtureFile.SCHEMA_VERSION,
        metadata=FixtureMetadata.create(),
        recordings=recordings,
        scrubbing_rules=[],
    )
    path = tmp_path / "replay_fixture.json"
    fixture.save(path)
    return path


# -- Given steps --------------------------------------------------------------


@given(
    parsers.parse('a fixture file with a recording of "{cmd}" with args "{args}"'),
    target_fixture="replay_fixture_path",
)
def fixture_with_single_recording(tmp_path: Path, cmd: str, args: str) -> Path:
    """Create a fixture file with a single recording.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    rec = _build_recording(cmd, args.split())
    return _save_fixture(tmp_path, [rec])


@given(
    parsers.parse(
        'a fixture file with {count:d} recordings of "{cmd}" with args "{args}"'
    ),
    target_fixture="replay_fixture_path",
)
def fixture_with_n_recordings(tmp_path: Path, count: int, cmd: str, args: str) -> Path:
    """Create a fixture file with *count* identical recordings.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    recs = [
        _build_recording(cmd, args.split(), RecordingSpec(sequence=i))
        for i in range(count)
    ]
    return _save_fixture(tmp_path, recs)


@given(
    parsers.parse(
        'a fixture file with a recording of "{invocation}"'
        ' and stdin "{stdin}" and env "{env_kv}"'
    ),
    target_fixture="replay_fixture_path",
)
def fixture_with_stdin_and_env(
    tmp_path: Path,
    invocation: str,
    stdin: str,
    env_kv: str,
) -> Path:
    """Create a fixture file with specific stdin and env_subset.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    cmd, *args = invocation.split()
    key, _, value = env_kv.partition("=")
    rec = _build_recording(
        cmd, args, RecordingSpec(stdin=stdin, env_subset={key: value})
    )
    return _save_fixture(tmp_path, [rec])


@given(
    parsers.parse(
        'a fixture file with two "{invocation}" recordings '
        "with different env specificity"
    ),
    target_fixture="replay_fixture_path",
)
def fixture_with_env_specificity(tmp_path: Path, invocation: str) -> Path:
    """Create a fixture with two recordings: one generic, one with env_subset.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    cmd, *args = invocation.split()
    recs = [
        # Generic recording with no env_subset
        _build_recording(
            cmd,
            args,
            RecordingSpec(sequence=0, env_subset={}, stdin=""),
        ),
        # Specific recording with env_subset
        _build_recording(
            cmd,
            args,
            RecordingSpec(sequence=1, env_subset={"FOO": "bar"}, stdin=""),
        ),
    ]
    # Change stdout to distinguish them
    recs[0] = dc.replace(recs[0], stdout="generic\n")
    recs[1] = dc.replace(recs[1], stdout="specific\n")
    return _save_fixture(tmp_path, recs)


@given(
    parsers.parse(
        'a fixture file with two "{invocation}" recordings with different stdin'
    ),
    target_fixture="replay_fixture_path",
)
def fixture_with_different_stdin(tmp_path: Path, invocation: str) -> Path:
    """Create a fixture with two recordings: different stdin values.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    cmd, *args = invocation.split()
    recs = [
        _build_recording(cmd, args, RecordingSpec(sequence=0, stdin="other")),
        _build_recording(cmd, args, RecordingSpec(sequence=1, stdin="hello")),
    ]
    # Change stdout to distinguish them
    recs[0] = dc.replace(recs[0], stdout="wrong\n")
    recs[1] = dc.replace(recs[1], stdout="right\n")
    return _save_fixture(tmp_path, recs)


@given(
    "a replay session targeting that fixture in strict mode",
    target_fixture="replay_session",
)
def replay_session_strict(replay_fixture_path: Path) -> ReplaySession:
    """Create a strict-mode ReplaySession.

    Returns
    -------
    ReplaySession
        A session configured with strict matching enabled.
    """
    return ReplaySession(replay_fixture_path, strict_matching=True)


@given(
    "a replay session targeting that fixture in fuzzy mode",
    target_fixture="replay_session",
)
def replay_session_fuzzy(replay_fixture_path: Path) -> ReplaySession:
    """Create a fuzzy-mode ReplaySession.

    Returns
    -------
    ReplaySession
        A session configured with fuzzy matching enabled.
    """
    return ReplaySession(replay_fixture_path, strict_matching=False)


# -- When steps ---------------------------------------------------------------


@when("the replay session is loaded")
def load_replay_session(replay_session: ReplaySession) -> None:
    """Load the fixture into the replay session."""
    replay_session.load()


@dc.dataclass(slots=True)
class _ReplayMatchRequest:
    """Normalized data for one replay match request."""

    command: str
    args: list[str]
    stdin: str = ""
    env: dict[str, str] | None = None


def _match_replay(
    replay_session: ReplaySession, request: _ReplayMatchRequest
) -> Response | None:
    """Match one normalized invocation against the replay session.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    invocation = Invocation(
        command=request.command,
        args=request.args,
        stdin=request.stdin,
        env={} if request.env is None else request.env,
    )
    return replay_session.match(invocation)


@when(
    parsers.parse('a replay invocation of "{cmd}" with args "{args}" is matched'),
    target_fixture="replay_match_result",
)
def match_replay_invocation(
    replay_session: ReplaySession, cmd: str, args: str
) -> Response | None:
    """Match an invocation against the replay session.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    return _match_replay(
        replay_session, _ReplayMatchRequest(command=cmd, args=args.split())
    )


@when(
    parsers.parse('a replay invocation of "{cmd}" with args "{args}" is matched again'),
    target_fixture="replay_match_result",
)
def match_replay_invocation_again(
    replay_session: ReplaySession, cmd: str, args: str
) -> Response | None:
    """Match a second invocation against the replay session.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    return _match_replay(
        replay_session, _ReplayMatchRequest(command=cmd, args=args.split())
    )


@when(
    parsers.parse(
        'a replay invocation of "{cmd}" with args "{args}"'
        " with different stdin and env is matched"
    ),
    target_fixture="replay_match_result",
)
def match_replay_with_different_stdin_env(
    replay_session: ReplaySession, cmd: str, args: str
) -> Response | None:
    """Match an invocation with deliberately different stdin and env.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    return _match_replay(
        replay_session,
        _ReplayMatchRequest(
            command=cmd,
            args=args.split(),
            stdin="completely different",
            env={"OTHER_KEY": "other_value"},
        ),
    )


@when(
    parsers.parse(
        'a replay invocation of "{invocation}" with env "{env_kv}" is matched'
    ),
    target_fixture="replay_match_result",
)
def match_replay_with_env(
    replay_session: ReplaySession, invocation: str, env_kv: str
) -> Response | None:
    """Match an invocation with specific environment.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    cmd, *args = invocation.split()
    key, _, value = env_kv.partition("=")
    return _match_replay(
        replay_session,
        _ReplayMatchRequest(command=cmd, args=args, env={key: value, "EXTRA": "val"}),
    )


@when(
    parsers.parse(
        'a replay invocation of "{invocation}" with stdin "{stdin}" is matched'
    ),
    target_fixture="replay_match_result",
)
def match_replay_with_stdin(
    replay_session: ReplaySession, invocation: str, stdin: str
) -> Response | None:
    """Match an invocation with specific stdin.

    Returns
    -------
    Response | None
        The matched response, or ``None`` if no recording matched.
    """
    cmd, *args = invocation.split()
    return _match_replay(
        replay_session, _ReplayMatchRequest(command=cmd, args=args, stdin=stdin)
    )


# -- Then steps ---------------------------------------------------------------


@then(parsers.parse('the replay match result is a response with stdout "{stdout}"'))
def replay_result_has_stdout(replay_match_result: Response | None, stdout: str) -> None:
    """Assert the match result is a Response with expected stdout."""
    assert replay_match_result is not None, "replay_match_result should not be None"
    assert isinstance(replay_match_result, Response), (
        "Expected isinstance(replay_match_result, Response)"
    )
    # Gherkin passes escape sequences as literal characters.
    expected = stdout.encode("utf-8").decode("unicode_escape")
    assert replay_match_result.stdout == expected, (
        "replay_match_result.stdout should equal expected"
    )


@then("the replay match result is None")
def replay_result_is_none(replay_match_result: Response | None) -> None:
    """Assert the match result is None."""
    assert replay_match_result is None, "replay_match_result should be None"


@then("all replay recordings are consumed")
def all_recordings_consumed(replay_session: ReplaySession) -> None:
    """Assert that all recordings have been consumed."""
    replay_session.verify_all_consumed()


@then("replay verify_all_consumed does not raise")
def verify_does_not_raise(replay_session: ReplaySession) -> None:
    """Assert that verify_all_consumed() completes without error."""
    replay_session.verify_all_consumed()


@then("replay verify_all_consumed raises VerificationError")
def verify_raises(replay_session: ReplaySession) -> None:
    """Assert that verify_all_consumed() raises VerificationError."""
    with pytest.raises(VerificationError):
        replay_session.verify_all_consumed()


@then("the replay match result is the more specific recording")
def replay_result_is_specific(replay_match_result: Response | None) -> None:
    """Assert the match result is the recording with env_subset."""
    assert replay_match_result is not None, "replay_match_result should not be None"
    assert replay_match_result.stdout == "specific\n", (
        "replay_match_result.stdout should equal 'specific\\n'"
    )


@then("the generic recording remains unconsumed")
def generic_recording_unconsumed(replay_session: ReplaySession) -> None:
    """Assert that index 0 (generic recording) was not consumed."""
    assert not replay_session.is_consumed(0), "Unexpected replay_session.is_consumed(0)"


@then("the replay match result is the recording with matching stdin")
def replay_result_matches_stdin(replay_match_result: Response | None) -> None:
    """Assert the match result is the recording with matching stdin."""
    assert replay_match_result is not None, "replay_match_result should not be None"
    assert replay_match_result.stdout == "right\n", (
        "replay_match_result.stdout should equal 'right\\n'"
    )


@then("the other recording remains unconsumed")
def other_recording_unconsumed(replay_session: ReplaySession) -> None:
    """Assert that index 0 (the other recording) was not consumed."""
    assert not replay_session.is_consumed(0), "Unexpected replay_session.is_consumed(0)"


def _parse_quoted_list(text: str) -> list[str]:
    """Split a comma-separated list of quoted Gherkin values.

    Returns
    -------
    list[str]
        The unquoted values, in order.
    """
    return [part.strip().strip('"') for part in text.split(",")]


@given(
    "a fixture file whose first recording stores args as a string",
    target_fixture="replay_fixture_path",
)
def fixture_with_string_args(tmp_path: Path) -> Path:
    """Write a fixture whose first recording has a string in ``args``.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    data = {
        "version": "1.0",
        "metadata": {
            "created_at": "2026-01-15T10:30:00+00:00",
            "cmdmox_version": "0.2.0",
            "platform": "linux",
            "python_version": "3.12.0",
        },
        "recordings": [
            {
                "sequence": 0,
                "command": "git",
                "args": "status",
                "stdin": "",
                "env_subset": {},
                "stdout": "ok\n",
                "stderr": "",
                "exit_code": 0,
                "timestamp": "2026-01-15T10:30:01+00:00",
                "duration_ms": 0,
            }
        ],
        "scrubbing_rules": [],
    }
    path = tmp_path / "corrupt_fixture.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@given(
    parsers.parse(
        'a fixture file with "{cmd}" "{args}" recordings {stdouts} '
        "in reverse sequence order"
    ),
    target_fixture="replay_fixture_path",
)
def fixture_with_reverse_sequence(
    tmp_path: Path,
    cmd: str,
    args: str,
    stdouts: str,
) -> Path:
    """Write recordings whose sequence values reverse their list order.

    Returns
    -------
    Path
        The path to the written fixture file.
    """
    values = _parse_quoted_list(stdouts)
    recs = []
    for position, stdout in enumerate(reversed(values)):
        base = _build_recording(
            cmd,
            args.split(),
            RecordingSpec(sequence=len(values) - 1 - position),
        )
        recs.append(dc.replace(base, stdout=f"{stdout}\n"))
    return _save_fixture(tmp_path, recs)


@when(
    "the replay session is loaded expecting an error",
    target_fixture="replay_error",
)
def load_replay_session_expecting_error(replay_session: ReplaySession) -> ValueError:
    """Load the fixture and capture the schema error.

    Returns
    -------
    ValueError
        The exception raised while loading.
    """
    with pytest.raises(ValueError, match="Invalid fixture schema") as excinfo:
        replay_session.load()
    return excinfo.value


@when(
    parsers.parse(
        'a replay invocation of "{cmd}" with args "{args}" is matched {count:d} times'
    ),
    target_fixture="replay_match_results",
)
def match_replay_invocation_times(
    replay_session: ReplaySession,
    cmd: str,
    args: str,
    count: int,
) -> list[str | None]:
    """Match the same invocation *count* times and collect each stdout.

    Returns
    -------
    list of str or None
        One entry per match, holding stdout or ``None`` for a miss.
    """
    results: list[str | None] = []
    for _ in range(count):
        response = _match_replay(
            replay_session, _ReplayMatchRequest(command=cmd, args=args.split())
        )
        results.append(None if response is None else response.stdout)
    return results


@then(parsers.parse("the replay match stdout values are {stdouts}"))
def replay_results_have_stdout(
    replay_match_results: list[str | None],
    stdouts: str,
) -> None:
    """Assert the collected stdout values, in order, ignoring line endings."""
    expected = _parse_quoted_list(stdouts)
    actual = [
        None if value is None else value.strip() for value in replay_match_results
    ]
    assert actual == expected, "actual should equal expected"


@then(parsers.parse('the replay error message should contain "{text}"'))
def replay_error_contains(replay_error: Exception, text: str) -> None:
    """Assert the captured replay error contains *text*."""
    assert text in str(replay_error), "text should be in str(replay_error)"
