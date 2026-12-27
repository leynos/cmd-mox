"""Tests for shim IPC dispatch deadlines."""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox import _shim_runtime as shim
from cmd_mox._shim_runtime import _execute_invocation
from cmd_mox.ipc import Invocation, _observability
from cmd_mox.unittests._shim_test_support import _assert_exit_code


def test_invocation_deadline_expiry_emits_bounded_event(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expiry before initial dispatch records one bounded failure."""
    invocation = Invocation(
        command="private-command", args=[], stdin="", env={}, invocation_id="abc"
    )
    monkeypatch.setattr(shim.time, "monotonic", lambda: 101.0)
    ticks = iter((200.0, 200.25))
    monkeypatch.setattr(shim.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(shim.path_utils, "IS_WINDOWS", False)

    def unexpected_request(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Reject dispatch after the shared deadline expires.

        Returns
        -------
        NoReturn
            Never returns because dispatch after expiry is a test failure.
        """
        return pytest.fail("expired invocation must not be dispatched")

    monkeypatch.setattr(shim, "invoke_server", unexpected_request)
    counters_before = _observability.counter_snapshot()
    with (
        _observability.capture_ipc_events() as events,
        pytest.raises(SystemExit) as exc,
    ):
        _execute_invocation(invocation, timeout=1.0, deadline=101.0)

    _assert_exit_code(exc, 1)
    assert capsys.readouterr().err == "IPC error: IPC operation timed out\n", (
        "Expiry changed the controlled IPC diagnostic"
    )
    [event] = events
    assert event.operation == "ipc.shim.ipc_request", "Wrong expiry operation"
    assert event.outcome == "deadline_expired", "Wrong expiry outcome"
    assert event.error_category == "TimeoutError", "Wrong expiry error category"
    assert event.transport == "unix", "Expiry lost its transport"
    assert event.correlation_id == "abc", "Expiry lost its invocation id"
    assert event.duration_ms == pytest.approx(250.0), (
        "Expiry duration must use the performance clock"
    )
    counts_after = _observability.counter_snapshot()
    assert (
        counts_after.get(event.key(), 0) == counters_before.get(event.key(), 0) + 1
    ), "Expiry must increment exactly one bounded event counter"


def test_passthrough_deadline_excludes_cuprum_import_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Cuprum import is not charged against the caller's IPC budget."""
    from cmd_mox.ipc import PassthroughRequest, Response

    invocation = Invocation(
        command="cmd", args=[], stdin="", env={}, invocation_id="abc"
    )
    directive = PassthroughRequest(
        invocation_id="abc", lookup_path="/bin", extra_env={}, timeout=2.0
    )
    deadlines: list[float | None] = []

    monkeypatch.setattr(shim.time, "monotonic", lambda: 100.0)

    def fake_invoke(
        _inv: Invocation, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Return the passthrough directive without consuming budget."""
        del timeout, deadline
        return Response(passthrough=directive)

    monkeypatch.setattr(shim, "invoke_server", fake_invoke)
    monkeypatch.setattr(
        shim, "_run_real_command", lambda *_args, **_kw: Response(exit_code=0)
    )
    # Pretend the import took 0.3s; the deadline must grow by exactly that.
    from cmd_mox._cuprum_execution import ImportOutcome

    monkeypatch.setattr(
        "cmd_mox._cuprum_execution.warm",
        lambda: ImportOutcome(available=True, elapsed=0.3),
        raising=False,
    )

    def fake_report(
        _result: object,
        timeout: float,
        *,
        deadline: float | None = None,
    ) -> Response:
        """Record the deadline the report received."""
        del timeout
        deadlines.append(deadline)
        return Response(stdout="done", exit_code=0)

    monkeypatch.setattr(shim, "report_passthrough_result", fake_report)

    _execute_invocation(invocation, timeout=1.0, deadline=101.0)

    assert deadlines == [pytest.approx(101.3)], (
        "the deadline was not extended by the Cuprum import cost"
    )


def test_passthrough_deadline_extends_for_a_slow_failed_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow failing Cuprum import still extends the deadline, so reporting runs.

    ``warm`` returns the elapsed time even when the import fails, and caches the
    failure so the launch falls back. The shim must extend its deadline by that
    time and still report the fallback child's result inside the budget.
    """
    from cmd_mox.ipc import PassthroughRequest, Response

    invocation = Invocation(
        command="cmd", args=[], stdin="", env={}, invocation_id="abc"
    )
    directive = PassthroughRequest(
        invocation_id="abc", lookup_path="/bin", extra_env={}, timeout=2.0
    )
    reported: list[float | None] = []

    monkeypatch.setattr(shim.time, "monotonic", lambda: 100.0)

    monkeypatch.setattr(
        shim,
        "invoke_server",
        lambda _inv, timeout, *, deadline=None: Response(passthrough=directive),
    )
    # A child that succeeds through the fallback path.
    monkeypatch.setattr(
        shim,
        "_run_real_command",
        lambda *_args, **_kw: Response(stdout="ok", exit_code=0),
    )
    # A failing import that still consumed 0.4s: warm returns the elapsed time
    # and records unavailability.
    from cmd_mox._cuprum_execution import ImportOutcome

    monkeypatch.setattr(
        "cmd_mox._cuprum_execution.warm",
        lambda: ImportOutcome(available=False, elapsed=0.4),
        raising=False,
    )

    def fake_report(
        _result: object, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Record the extended deadline the report received."""
        del timeout
        reported.append(deadline)
        return Response(stdout="ok", exit_code=0)

    monkeypatch.setattr(shim, "report_passthrough_result", fake_report)

    _execute_invocation(invocation, timeout=1.0, deadline=101.0)

    assert reported == [pytest.approx(101.4)], (
        "a slow failed import did not extend the deadline"
    )


def test_execute_invocation_shares_deadline_with_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passthrough reporting receives only the original request's remainder."""
    from cmd_mox.ipc import PassthroughRequest, PassthroughResult, Response

    invocation = Invocation(
        command="cmd", args=[], stdin="", env={}, invocation_id="abc"
    )
    directive = PassthroughRequest(
        invocation_id="abc", lookup_path="/bin", extra_env={}, timeout=2.0
    )
    intermediate = Response(passthrough=directive)
    final = Response(stdout="done", stderr="", exit_code=0)
    now = {"value": 100.0}
    timeouts: list[float] = []
    deadlines: list[float | None] = []

    monkeypatch.setattr(shim.time, "monotonic", lambda: now["value"])

    def fake_invoke(
        _inv: Invocation, timeout: float, *, deadline: float | None = None
    ) -> Response:
        """Record the initial IPC budget and advance the fake clock."""
        timeouts.append(timeout)
        deadlines.append(deadline)
        now["value"] = 100.6
        return intermediate

    monkeypatch.setattr(shim, "invoke_server", fake_invoke)
    monkeypatch.setattr(
        shim, "_run_real_command", lambda *_args, **_kw: Response(exit_code=0)
    )
    # Cuprum's import cost is excluded from the caller's budget by extending the
    # deadline; pin the extension to a known value.
    from cmd_mox._cuprum_execution import ImportOutcome

    monkeypatch.setattr(
        "cmd_mox._cuprum_execution.warm",
        lambda: ImportOutcome(available=True, elapsed=0.0),
        raising=False,
    )

    def fake_report(
        _result: PassthroughResult,
        timeout: float,
        *,
        deadline: float | None = None,
    ) -> Response:
        """Record the remaining budget passed to passthrough reporting."""
        timeouts.append(timeout)
        deadlines.append(deadline)
        return final

    monkeypatch.setattr(shim, "report_passthrough_result", fake_report)

    result = _execute_invocation(invocation, timeout=1.0, deadline=101.0)

    assert result is final, "passthrough report response was not returned"
    assert timeouts == pytest.approx([1.0, 0.4]), (
        "passthrough reporting did not receive the original deadline's remainder"
    )
    assert deadlines == [101.0, 101.0], "The absolute deadline must span both IPC calls"
