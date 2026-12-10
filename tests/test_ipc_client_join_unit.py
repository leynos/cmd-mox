"""Unit tests for the IPC client's budgeted join and cancellation helpers."""

from __future__ import annotations

import functools
import threading
import time
import typing as typ

import pytest

from cmd_mox.ipc import _deadline, client
from cmd_mox.unittests.test_ipc_deadline import _FakeClock
from tests._ipc_client_fakes import (
    _SAFETY_TIMEOUT,
    _advance_clock_on_join,
    _ControlledWorker,
    _event_blocked_worker,
    _join_bounded,
)


def test_join_with_timeout_reports_the_exact_timeout_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled worker still leaves the caller with the base timeout text."""
    monkeypatch.setattr(client, "IO_CANCEL_GRACE", 1.0)
    worker = _ControlledWorker(exits_on_cancel=True)
    cancels: list[str] = []

    def cancel() -> None:
        """Record the cancellation and end the worker."""
        cancels.append("called")
        worker.released = True

    with pytest.raises(TimeoutError) as excinfo:
        client._join_with_timeout_and_cancel(
            typ.cast("threading.Thread", worker), time.monotonic() + 0.01, cancel
        )

    assert worker.joins[0] == pytest.approx(0.01, abs=0.005), (
        "the caller did not join for its budget"
    )
    assert cancels == ["called"], "the timeout did not cancel the worker"
    assert not worker.is_alive(), (
        "the timeout was reported while the cancelled worker still ran"
    )
    assert str(excinfo.value) == "IPC client operation timed out", (
        "the timeout message changed"
    )


def test_join_with_timeout_names_a_wedged_worker_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that ignores cancellation is named in the exact timeout text."""
    monkeypatch.setattr(client, "IO_CANCEL_GRACE", 0.01)
    worker = _ControlledWorker(exits_on_cancel=False)

    with pytest.raises(TimeoutError) as excinfo:
        client._join_with_timeout_and_cancel(
            typ.cast("threading.Thread", worker),
            time.monotonic() + 0.01,
            lambda: None,
        )

    assert worker.joins, "the caller never joined the worker"
    assert worker.joins[0] == pytest.approx(0.01, abs=0.005), (
        "the caller did not join for its budget"
    )
    grace_joins = worker.joins[1:]
    assert all(budget is not None and 0 < budget <= 0.05 for budget in grace_joins), (
        "the cancellation grace joined without a bounded timeout"
    )
    assert str(excinfo.value) == (
        "IPC client operation timed out; the I/O worker did not exit after cancellation"
    ), "the wedged-worker suffix changed"


def test_cancel_and_await_worker_waits_for_a_real_worker_to_exit() -> None:
    """Cancellation is offered to a real worker and its exit is awaited."""
    worker, release = _event_blocked_worker()
    cancels: list[str] = []

    def cancel() -> None:
        """Record the cancellation and release the worker."""
        cancels.append("called")
        release.set()

    try:
        exited = client._cancel_and_await_worker(worker, cancel)
        assert not worker.is_alive(), (
            "the helper returned while the cancelled worker still ran"
        )
    finally:
        release.set()
    _join_bounded(worker)

    assert cancels == ["called"], "the worker was never cancelled"
    assert exited is True, "the helper did not observe the cancelled worker exit"


def test_join_with_timeout_returns_promptly_for_a_finished_worker() -> None:
    """A worker that has already exited is accepted without cancellation."""
    cancel_calls: list[str] = []

    def cancel() -> None:
        """Record an unexpected cancellation."""
        cancel_calls.append("called")

    worker = threading.Thread(target=lambda: None, daemon=True)
    worker.start()
    worker.join(_SAFETY_TIMEOUT)

    client._join_with_timeout_and_cancel(worker, 0.05, cancel)

    assert not cancel_calls, "a finished worker was cancelled"


def test_join_wait_is_sliced_at_the_platform_join_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline beyond ``Thread.join``'s limit is joined in slices.

    ``Thread.join`` raises ``OverflowError`` above ``threading.TIMEOUT_MAX``;
    a deadline that far away must still be honoured as a joined wait rather
    than an exception, with cancellation once the deadline is spent.
    """
    clock = _FakeClock(time.monotonic())
    monkeypatch.setattr(
        client,
        "remaining_or_none",
        functools.partial(_deadline.remaining_or_none, clock=clock),
    )
    worker = _ControlledWorker(exits_on_cancel=True)
    _advance_clock_on_join(worker, clock, monkeypatch)
    cancels: list[str] = []

    def cancel() -> None:
        """Record the cancellation and end the worker."""
        cancels.append("called")
        worker.released = True

    with pytest.raises(TimeoutError):
        client._join_with_timeout_and_cancel(
            typ.cast("threading.Thread", worker),
            clock.now + 2 * threading.TIMEOUT_MAX,
            cancel,
        )

    first, second = worker.joins[:2]
    assert first == pytest.approx(threading.TIMEOUT_MAX), (
        "the join wait was not sliced at the platform limit"
    )
    assert second == pytest.approx(threading.TIMEOUT_MAX), (
        "the second join wait was not sliced at the platform limit"
    )
    assert all(
        wait is not None and wait <= threading.TIMEOUT_MAX for wait in worker.joins
    ), "a join wait exceeded the platform limit"
    assert cancels == ["called"], "the worker was not cancelled after the budget"


def test_join_stops_when_the_first_slice_outlives_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A join that returns past the deadline cancels without another join."""
    clock = _FakeClock(time.monotonic())
    monkeypatch.setattr(
        client,
        "remaining_or_none",
        functools.partial(_deadline.remaining_or_none, clock=clock),
    )
    monkeypatch.setattr(client, "IO_CANCEL_GRACE", 0.01)
    worker = _ControlledWorker(exits_on_cancel=True)
    real_join = worker.join

    def late_join(timeout: float | None = None) -> bool:
        """Return one second later than the wait that was asked for."""
        if timeout is not None:
            clock.now += timeout + 1.0
        return real_join(timeout)

    monkeypatch.setattr(worker, "join", late_join)
    cancels: list[str] = []

    def cancel() -> None:
        """Record the cancellation and end the worker."""
        cancels.append("called")
        worker.released = True

    with pytest.raises(TimeoutError):
        client._join_with_timeout_and_cancel(
            typ.cast("threading.Thread", worker), clock.now + 0.05, cancel
        )

    assert worker.joins == [pytest.approx(0.05)], (
        "a second deadline join ran after the deadline had passed"
    )
    assert cancels == ["called"], "the late join did not cancel the worker"
