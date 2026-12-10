"""Shared test doubles for the IPC client's blocking-I/O unit tests."""

from __future__ import annotations

import threading
import typing as typ

if typ.TYPE_CHECKING:
    import pytest

    from cmd_mox.unittests.test_ipc_deadline import _FakeClock

#: Upper bound used so a wedged worker cannot hang the suite.
_SAFETY_TIMEOUT = 5.0


def _event_blocked_worker() -> tuple[threading.Thread, threading.Event]:
    """Start a daemon worker that stays alive until its release event is set.

    This is real-thread coverage of the cancellation lifecycle. The wait is
    bounded so the worker terminates even when a mutant never cancels it:
    the suite then fails on its assertions rather than hanging.

    Returns
    -------
    tuple[threading.Thread, threading.Event]
        The started daemon thread and the event that ends it.

    Raises
    ------
    AssertionError
        If the worker never starts.
    """
    release = threading.Event()
    started = threading.Event()

    def block() -> None:
        """Stay alive until the test releases the worker."""
        started.set()
        release.wait(_SAFETY_TIMEOUT)

    worker = threading.Thread(target=block, daemon=True)
    worker.start()
    if not started.wait(_SAFETY_TIMEOUT):
        msg = "the worker never started"
        raise AssertionError(msg)
    return worker, release


def _join_bounded(worker: threading.Thread) -> None:
    """Release-safe join used by test clean-up.

    Raises
    ------
    AssertionError
        If the worker outlives the bounded join.
    """
    worker.join(_SAFETY_TIMEOUT)
    if worker.is_alive():
        msg = "the worker outlived the test"
        raise AssertionError(msg)


class _ControlledWorker:
    """Thread stand-in whose liveness the test releases explicitly.

    The timeout branch must be observed without depending on how promptly a
    real thread is scheduled. A release flag makes the worker's state
    deterministic, and because ``join`` never blocks, a mutant that drops the
    join timeout still fails the assertions instead of hanging the suite.
    """

    def __init__(self, *, exits_on_cancel: bool) -> None:
        """Choose whether cancelling the worker ends it."""
        self.exits_on_cancel = exits_on_cancel
        self.released = False
        self.joins: list[float | None] = []

    def start(self) -> None:
        """Run no target; the test drives the worker's state instead."""

    def join(self, timeout: float | None = None) -> bool:
        """Record the budget and report whether the worker had exited."""
        self.joins.append(timeout)
        return not self.is_alive()

    def is_alive(self) -> bool:
        """Report liveness until the worker is released, if it ever is."""
        return not (self.exits_on_cancel and self.released)


def _advance_clock_on_join(
    worker: _ControlledWorker,
    clock: _FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make *worker*'s joins advance *clock* by the wait they were given."""
    real_join = worker.join

    def advance_join(timeout: float | None = None) -> bool:
        """Advance the clock, then join as the worker would."""
        if timeout is not None:
            clock.now += timeout
        return real_join(timeout)

    monkeypatch.setattr(worker, "join", advance_join)
