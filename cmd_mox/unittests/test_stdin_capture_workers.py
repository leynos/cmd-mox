"""Worker registry, abandonment and failure tests for stdin capture."""

from __future__ import annotations

import threading
import typing as typ

import pytest

from cmd_mox import _stdin_capture as capture
from cmd_mox.errors import StdinTimeoutError
from cmd_mox.unittests._stdin_capture_fakes import (
    _Clock,
    _join_workers,
    _read,
    _Stream,
    _StreamError,
    _SystemDouble,
)

pytestmark = pytest.mark.usefixtures("no_outstanding_workers")

# --- Worker specification ---------------------------------------------------


def test_worker_spec_records_every_capture_field() -> None:
    """The worker spec carries the capture's deadline, clock and system."""
    clock = _Clock()
    system = _SystemDouble()
    worker_capture = capture._Capture(
        _Stream(),
        1.25,
        3.5,
        clock,
        capture._Plan("fallback"),
        system,
    )
    abandoned: list[threading.Thread] = []

    def abandon(worker: threading.Thread) -> None:
        """Record an abandoned worker."""
        abandoned.append(worker)

    spec = capture._worker_spec(worker_capture, abandon)

    assert spec == capture._WorkerSpec(
        name="cmd-mox-stdin-reader",
        timeout=1.25,
        deadline=3.5,
        clock=clock,
        abandon=abandon,
        system=system,
    ), "the worker spec did not carry every capture field"


# --- Worker registry and abandonment ----------------------------------------


def test_register_worker_keeps_one_entry_per_live_worker() -> None:
    """Registering the same live worker twice leaves a single entry."""
    release = threading.Event()
    started = threading.Event()

    def block() -> None:
        """Block until the test releases the worker."""
        started.set()
        release.wait(5.0)

    worker = threading.Thread(target=block, name="registered-worker", daemon=True)
    worker.start()
    assert started.wait(5.0), "the registered worker did not start"
    saved = list(capture._WORKERS)
    try:
        # An abandoned worker from an earlier test may still be alive; isolate
        # this assertion from it and restore the saved entries afterwards.
        capture._WORKERS.clear()
        capture._register_worker(worker)
        capture._register_worker(worker)

        entries = [entry for entry in capture._WORKERS if entry is worker]
        assert entries == [worker], "the same live worker was recorded twice"
        assert capture.outstanding_workers() == (worker,), (
            "the live worker was not reported once"
        )
    finally:
        capture._WORKERS[:] = saved
        release.set()
        _join_workers(worker)


def test_register_worker_prunes_finished_entries() -> None:
    """A finished entry is dropped when the next worker registers."""
    finished = threading.Thread(target=lambda: None, daemon=True)
    finished.start()
    finished.join(5.0)
    release = threading.Event()
    started = threading.Event()

    def block() -> None:
        """Block until the test releases the worker."""
        started.set()
        release.wait(5.0)

    worker = threading.Thread(target=block, daemon=True)
    saved = list(capture._WORKERS)
    try:
        capture._WORKERS[:] = [finished]
        worker.start()
        assert started.wait(5.0), "the new worker did not start"
        capture._register_worker(worker)

        assert finished not in capture._WORKERS, (
            "a finished worker was kept in the registry"
        )
        assert capture.outstanding_workers() == (worker,), (
            "the new worker was not registered"
        )
    finally:
        capture._WORKERS[:] = saved
        release.set()
        _join_workers(worker)


def test_await_worker_abandons_and_registers_a_live_worker() -> None:
    """An expired worker is abandoned once, registered and reported alive."""
    release = threading.Event()
    started = threading.Event()

    def block() -> None:
        """Block until the test releases the worker."""
        started.set()
        release.wait(5.0)

    abandoned: list[threading.Thread] = []
    spec = capture._WorkerSpec(
        name="cmd-mox-stdin-reader",
        timeout=0.5,
        deadline=0.0,
        clock=_Clock(),
        abandon=abandoned.append,
        system=_SystemDouble(),
    )
    try:
        with pytest.raises(StdinTimeoutError) as excinfo:
            capture._await_worker(block, spec)
        workers = capture.outstanding_workers()
    finally:
        release.set()
        _join_workers(*capture.outstanding_workers())

    assert started.is_set(), "the abandoned worker never started"
    assert excinfo.value.timeout == pytest.approx(0.5), (
        "the configured timeout was not recorded"
    )
    assert excinfo.value.worker_alive is True, "the blocked worker should live"
    assert len(abandoned) == 1, "the worker was not abandoned exactly once"
    assert workers == (abandoned[0],), "the abandoned worker was not registered"
    assert workers[0].name == "cmd-mox-stdin-reader", (
        "the worker lost its diagnostic thread name"
    )


# --- Worker errors ----------------------------------------------------------


class _WorkerInterruptError(BaseException):
    """Non-``Exception`` failure raised by a worker."""


class _InterruptingStream(_Stream):
    """Stream whose read raises a non-``Exception`` failure."""

    @typ.override
    def read(self) -> str:
        """Raise the interrupt from the worker.

        Raises
        ------
        _WorkerInterruptError
            Always.
        """
        msg = "worker interrupted"
        raise _WorkerInterruptError(msg)


def test_fallback_reraises_non_exception_worker_failures() -> None:
    """A ``BaseException`` from the worker is re-raised unchanged."""
    with pytest.raises(_WorkerInterruptError, match="worker interrupted"):
        _read(_InterruptingStream(), 1.0, _Clock())


def test_fallback_timeout_wins_over_a_late_worker_error() -> None:
    """A worker failure observed after the deadline is discarded."""
    release = threading.Event()
    started = threading.Event()

    class _LateFailureStream(_Stream):
        """Stream whose read fails only after the deadline has expired."""

        @typ.override
        def read(self) -> str:
            """Block until released, then report a stream failure.

            Raises
            ------
            _StreamError
                After the test releases the abandoned worker.
            """
            started.set()
            release.wait(5.0)
            msg = "late failure"
            raise _StreamError(msg)

    try:
        with pytest.raises(StdinTimeoutError):
            _read(_LateFailureStream(), 0.05, _Clock())
    finally:
        release.set()
        _join_workers(*capture.outstanding_workers())

    assert started.is_set(), "the late-failing worker never started"
