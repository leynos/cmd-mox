"""Unit tests for passthrough coordination behaviour."""

from __future__ import annotations

import math
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import given

from cmd_mox.expectations import Expectation
from cmd_mox.ipc import Invocation, PassthroughRequest, PassthroughResult, Response
from cmd_mox.passthrough import PassthroughConfig, PassthroughCoordinator

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    from cmd_mox.test_doubles import CommandDouble


class _FakeDouble:
    """Minimal double exposing an expectation with a fixed environment."""

    def __init__(
        self,
        env: dict[str, str],
        recording_session: _RecordingSessionStub | None = None,
    ) -> None:
        """Attach an expectation built from *env* and an optional session."""
        self.expectation = Expectation(name="echo", env=env)
        self._recording_session = recording_session


class _RecordingSessionStub:
    """Capture what ``finalize_result`` forwards to ``RecordingSession.record``."""

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.recordings: list[
            tuple[Invocation, object, int, frozenset[str] | None]
        ] = []

    def record(
        self,
        invocation: Invocation,
        response: object,
        *,
        duration_ms: int = 0,
        explicit_keys: frozenset[str] | None = None,
    ) -> None:
        """Store one forwarded call for later assertion."""
        self.recordings.append((invocation, response, duration_ms, explicit_keys))


def _make_invocation(command: str = "echo") -> Invocation:
    """Build an invocation for *command* with fixed arguments and empty stdin."""
    return Invocation(command=command, args=["hi"], stdin="", env={})


def _prepare(
    coordinator: PassthroughCoordinator,
    double: CommandDouble,
    invocation: Invocation,
    config: PassthroughConfig,
) -> Response:
    """Prepare a request using the double's current expectation environment."""
    return coordinator.prepare_request(
        double,
        invocation,
        config,
        expectation_env=double.expectation.env,
    )


def _prepare_and_finalize(
    coordinator: PassthroughCoordinator,
    double: CommandDouble,
    invocation: Invocation,
    config: PassthroughConfig,
) -> None:
    """Prepare a request and finalise it with an empty successful result."""
    response = _prepare(coordinator, double, invocation, config)
    directive = response.passthrough
    assert directive is not None
    coordinator.finalize_result(
        PassthroughResult(
            invocation_id=directive.invocation_id,
            stdout="",
            stderr="",
            exit_code=0,
        )
    )


def test_prepare_request_registers_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """Coordinator should record invocations until results arrive."""
    coordinator = PassthroughCoordinator()
    double = typ.cast("CommandDouble", _FakeDouble({"PATH": "/usr/bin"}))
    invocation = _make_invocation()

    config = PassthroughConfig(lookup_path="/usr/bin", timeout=2.0)
    response = _prepare(coordinator, double, invocation, config)

    assert response.passthrough is not None
    assert response.passthrough.lookup_path == "/usr/bin"
    assert math.isclose(response.passthrough.timeout, 2.0)
    assert response.passthrough.extra_env == {"PATH": "/usr/bin"}
    assert response.env == {"PATH": "/usr/bin"}


def _unrecorded_commands(
    coordinator: PassthroughCoordinator, double: CommandDouble
) -> list[str]:
    """Return the commands of *double*'s unrecorded invocations."""
    return [
        invocation.command
        for pending_double, invocation in coordinator.unrecorded_invocations()
        if pending_double is double
    ]


def test_unrecorded_invocations_are_scoped_to_the_double() -> None:
    """Only the requested double's unrecorded invocations are returned."""
    coordinator = PassthroughCoordinator()
    first = typ.cast("CommandDouble", _FakeDouble({}))
    second = typ.cast("CommandDouble", _FakeDouble({}))
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)

    first_response = _prepare(coordinator, first, _make_invocation("one"), config)
    _prepare(coordinator, second, _make_invocation("two"), config)

    assert _unrecorded_commands(coordinator, first) == ["one"]

    directive = first_response.passthrough
    assert directive is not None
    coordinator.finalize_result(
        PassthroughResult(
            invocation_id=directive.invocation_id,
            stdout="",
            stderr="",
            exit_code=0,
        )
    )

    # Finalisation alone does not remove the call: the controller records it
    # afterwards, and verification must still see it until then.
    assert _unrecorded_commands(coordinator, first) == ["one"]

    coordinator.mark_recorded(directive.invocation_id)
    assert _unrecorded_commands(coordinator, first) == []


def test_expired_invocation_stays_unrecorded_after_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pruning a pending entry leaves the expired call countable."""
    now = 100.0

    def fake_monotonic() -> float:
        """Return the test's current monotonic time."""
        return now

    monkeypatch.setattr("cmd_mox.passthrough.time.monotonic", fake_monotonic)
    coordinator = PassthroughCoordinator(cleanup_ttl=5.0)
    double = typ.cast("CommandDouble", _FakeDouble({}))
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)
    response = _prepare(coordinator, double, _make_invocation("slow"), config)
    directive = response.passthrough
    assert directive is not None

    now += 10.0
    # A normal coordinator access prunes the expired pending entry, and the
    # late result is rejected. The call must still count as unrecorded.
    with pytest.raises(RuntimeError, match="Unexpected passthrough result"):
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id=directive.invocation_id,
                stdout="",
                stderr="",
                exit_code=0,
            )
        )

    assert _unrecorded_commands(coordinator, double) == ["slow"]


def test_reset_clears_pending_and_unrecorded() -> None:
    """A new replay starts with no pending or unrecorded invocations."""
    coordinator = PassthroughCoordinator()
    double = typ.cast("CommandDouble", _FakeDouble({}))
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)
    response = _prepare(coordinator, double, _make_invocation("one"), config)
    directive = response.passthrough
    assert directive is not None

    coordinator.reset()

    assert coordinator.unrecorded_invocations() == []
    with pytest.raises(RuntimeError, match="Unexpected passthrough result"):
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id=directive.invocation_id,
                stdout="",
                stderr="",
                exit_code=0,
            )
        )


@pytest.mark.parametrize(
    ("initial_env", "extra_env", "expected_merged"),
    [
        pytest.param(
            {"ALPHA": "1"},
            {"BETA": "2"},
            {"ALPHA": "1", "BETA": "2"},
            id="merges_extra_env",
        ),
        pytest.param(
            {"SHARED": "expected"},
            {"SHARED": "override"},
            {"SHARED": "override"},
            id="extra_env_overrides_keys",
        ),
    ],
)
def test_prepare_request_extra_env_behavior(
    initial_env: dict[str, str],
    extra_env: dict[str, str],
    expected_merged: dict[str, str],
) -> None:
    """Extra env should extend and override expectation env as needed."""
    coordinator = PassthroughCoordinator()
    double = typ.cast("CommandDouble", _FakeDouble(initial_env))
    invocation = _make_invocation()

    config = PassthroughConfig(
        lookup_path="/bin",
        timeout=1.0,
        extra_env=extra_env,
    )
    response = _prepare(coordinator, double, invocation, config)

    assert response.passthrough is not None
    assert response.passthrough.extra_env == expected_merged
    assert response.env == expected_merged


def test_finalize_result_returns_response_and_clears() -> None:
    """Finalisation should return stored data and clear pending state."""
    coordinator = PassthroughCoordinator()
    double = typ.cast("CommandDouble", _FakeDouble({"EXTRA": "1"}))
    invocation = _make_invocation("tool")
    invocation.env.update({"EXTRA": "1"})
    config = PassthroughConfig(lookup_path="/opt/bin", timeout=1.0)
    response = _prepare(coordinator, double, invocation, config)
    directive = response.passthrough
    assert directive is not None

    result = PassthroughResult(
        invocation_id=directive.invocation_id,
        stdout="out",
        stderr="err",
        exit_code=3,
    )

    resolved_double, stored_invocation, final_response = coordinator.finalize_result(
        result
    )

    assert resolved_double is double
    assert stored_invocation.command == "tool"
    assert final_response.exit_code == 3
    assert final_response.env == {"EXTRA": "1"}
    assert stored_invocation.env == {"EXTRA": "1"}


def test_finalize_result_rejects_unknown_invocation() -> None:
    """Unexpected invocation IDs should raise a RuntimeError."""
    coordinator = PassthroughCoordinator()

    with pytest.raises(RuntimeError, match="Unexpected passthrough result"):
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id="missing",
                stdout="",
                stderr="",
                exit_code=0,
            )
        )


def test_expired_requests_are_pruned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests past their TTL should be purged on subsequent activity."""
    now = 100.0

    def fake_monotonic() -> float:
        """Return the test's current monotonic time."""
        return now

    monkeypatch.setattr("cmd_mox.passthrough.time.monotonic", fake_monotonic)

    coordinator = PassthroughCoordinator(cleanup_ttl=5.0)
    double = typ.cast("CommandDouble", _FakeDouble({}))
    invocation = _make_invocation("slow")
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)
    directive = _prepare(coordinator, double, invocation, config)
    assert directive.passthrough is not None
    pending_id = directive.passthrough.invocation_id

    now += 10.0  # advance beyond cleanup TTL
    with pytest.raises(RuntimeError, match="Unexpected passthrough result"):
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id=pending_id,
                stdout="",
                stderr="",
                exit_code=0,
            )
        )


def test_finalize_records_expectation_keys_not_extra_env() -> None:
    """Only ``.with_env()`` keys are explicit; ``extra_env`` additions are not."""
    session = _RecordingSessionStub()
    double = typ.cast("CommandDouble", _FakeDouble({"EXPECTED": "1"}, session))
    coordinator = PassthroughCoordinator()
    invocation = _make_invocation("git")
    invocation.env.update({"EXPECTED": "1", "EXTRA": "2", "CALLER": "3"})
    config = PassthroughConfig(
        lookup_path="/bin",
        timeout=1.0,
        extra_env={"EXTRA": "2"},
    )

    _prepare_and_finalize(coordinator, double, invocation, config)

    _, _, _, explicit_keys = session.recordings[0]
    assert explicit_keys == frozenset({"EXPECTED"})


def test_finalize_records_caller_invocation_without_injected_values() -> None:
    """The stored invocation is a copy of the caller's environment."""
    session = _RecordingSessionStub()
    double = typ.cast("CommandDouble", _FakeDouble({"EXPECTED": "2"}, session))
    coordinator = PassthroughCoordinator()
    invocation = _make_invocation("git")
    invocation.env.update({"CALLER": "1"})
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)

    _prepare_and_finalize(coordinator, double, invocation, config)

    stored_invocation, _, _, explicit_keys = session.recordings[0]
    assert stored_invocation.env == {"CALLER": "1"}
    assert explicit_keys == frozenset({"EXPECTED"})


def test_prepare_request_uses_supplied_snapshot() -> None:
    """The caller's validated snapshot wins over the live expectation."""
    session = _RecordingSessionStub()
    double = typ.cast("CommandDouble", _FakeDouble({"LATE_KEY": "late"}, session))
    coordinator = PassthroughCoordinator()
    invocation = _make_invocation("git")
    config = PassthroughConfig(lookup_path="/bin", timeout=1.0)

    response = coordinator.prepare_request(
        double,
        invocation,
        config,
        expectation_env={"EARLY_KEY": "early"},
    )
    directive = response.passthrough
    assert directive is not None
    assert directive.extra_env == {"EARLY_KEY": "early"}
    assert response.env == {"EARLY_KEY": "early"}

    coordinator.finalize_result(
        PassthroughResult(
            invocation_id=directive.invocation_id,
            stdout="",
            stderr="",
            exit_code=0,
        )
    )

    _, _, _, explicit_keys = session.recordings[0]
    assert explicit_keys == frozenset({"EARLY_KEY"})


_KEY_NAMES = st.sampled_from(["ALPHA", "BETA", "GAMMA", "DELTA", "EPSILON"])


@st.composite
def _snapshots_and_completion_order(
    draw: st.DrawFn,
) -> tuple[list[dict[str, str]], list[int]]:
    """Generate per-request key snapshots and a completion-order permutation."""
    snapshots = draw(
        st.lists(
            st.dictionaries(_KEY_NAMES, st.text(min_size=1, max_size=6), max_size=4),
            min_size=1,
            max_size=5,
        )
    )
    order = draw(st.permutations(range(len(snapshots))))
    return snapshots, order


def _prepare_snapshots(
    coordinator: PassthroughCoordinator,
    double: CommandDouble,
    snapshots: list[dict[str, str]],
    config: PassthroughConfig,
) -> list[PassthroughRequest]:
    """Prepare one request per snapshot, replacing the expectation each time."""
    directives = []
    for index, snapshot in enumerate(snapshots):
        double.expectation = Expectation(name="git", env=dict(snapshot))
        invocation = Invocation(
            command="git", args=[str(index)], stdin="", env=dict(snapshot)
        )
        response = coordinator.prepare_request(
            double,
            invocation,
            config,
            expectation_env=snapshot,
        )
        directive = response.passthrough
        assert directive is not None
        directives.append(directive)
        # Replace the expectation before preparing the next request, so a
        # finalisation-time read would record the wrong keys.
        double.expectation = Expectation(name="git", env={"REPLACED": "yes"})
    return directives


@given(case=_snapshots_and_completion_order())
def test_each_request_records_its_preparation_time_snapshot(
    case: tuple[list[dict[str, str]], list[int]],
) -> None:
    """Out-of-order completions keep the keys captured when each was prepared."""
    snapshots, order = case
    session = _RecordingSessionStub()
    double = typ.cast("CommandDouble", _FakeDouble({}, session))
    coordinator = PassthroughCoordinator()
    config = PassthroughConfig(lookup_path="/bin", timeout=60.0)

    directives = _prepare_snapshots(coordinator, double, snapshots, config)
    for index in order:
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id=directives[index].invocation_id,
                stdout="",
                stderr="",
                exit_code=0,
            )
        )

    recorded = {
        invocation.args[0]: explicit_keys
        for invocation, _, _, explicit_keys in session.recordings
    }
    expected = {
        str(index): frozenset(snapshot) for index, snapshot in enumerate(snapshots)
    }
    assert recorded == expected


@pytest.mark.parametrize(("end", "expected_ms"), [(10.375, 375), (9.0, 0)])
def test_recording_keeps_the_request_snapshot(end: float, expected_ms: int) -> None:
    """The recorder receives original inputs and the bounded completion duration."""
    readings = iter([10.0, end])
    coordinator = PassthroughCoordinator(duration_clock=lambda: next(readings))
    session = _RecordingSessionStub()
    double = typ.cast("CommandDouble", _FakeDouble({"A": "old"}, session))
    invocation = Invocation(
        command="echo", args=["initial"], stdin="input", env={"A": "old"}
    )
    directive = _prepare(
        coordinator,
        double,
        invocation,
        PassthroughConfig(lookup_path="/bin", timeout=5.0),
    ).passthrough
    assert directive is not None, "Missing passthrough directive"
    identifier = directive.invocation_id
    assert identifier, "Missing passthrough identifier"
    invocation.args.clear()
    invocation.env.clear()
    _, stored, response = coordinator.finalize_result(
        PassthroughResult(
            invocation_id=identifier, stdout="out", stderr="err", exit_code=7
        )
    )
    assert stored.args == ["initial"], "Arguments were not copied"
    assert stored.stdin == "input", "Standard input lost"
    assert stored.invocation_id == identifier, "Stored identifier changed"
    assert stored.command == "echo", "Command changed"
    assert response == Response(
        stdout="out", stderr="err", exit_code=7, env={"A": "old"}
    ), "Response mismatch"
    assert session.recordings == [(stored, response, expected_ms, frozenset({"A"}))], (
        "Recording lost duration or explicit keys"
    )
    coordinator.mark_recorded(identifier)
    coordinator.mark_recorded(identifier)


def test_pending_result_expires_at_the_default_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject completion at five minutes while preserving the in-flight snapshot."""
    now = 10.0
    monkeypatch.setattr("cmd_mox.passthrough.time.monotonic", lambda: now)
    coordinator = PassthroughCoordinator()
    double = typ.cast("CommandDouble", _FakeDouble({}))
    invocation = _make_invocation()
    _prepare(
        coordinator,
        double,
        invocation,
        PassthroughConfig(lookup_path="/bin", timeout=1.0),
    )
    [(_, pending)] = coordinator.unrecorded_invocations()
    assert (pending.stdout, pending.stderr, pending.exit_code) == ("", "", 0), (
        "Unexpected pending output"
    )
    identifier = pending.invocation_id
    assert identifier is not None, "Missing pending identifier"
    now += 300.0
    with pytest.raises(RuntimeError, match="Unexpected passthrough result"):
        coordinator.finalize_result(
            PassthroughResult(
                invocation_id=identifier, stdout="", stderr="", exit_code=0
            )
        )
