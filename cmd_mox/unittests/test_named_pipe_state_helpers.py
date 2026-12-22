"""State initialisation, disposal, and client-join helper tests.

These tests cover the per-state helpers that are independent of the accept loop:
lazy stop events, cancellation and disposal, thread tracking, and bounded joins.
"""

from __future__ import annotations

import threading
import time
import typing as typ

import pytest

from cmd_mox.ipc._named_pipe_limits import join_threads_before
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    UNEXPECTED_WINERROR,
    FakeEventHandle,
    FakeNamedPipeBackend,
    FakePyWinTypes,
    FakeWin32Event,
    FakeWin32File,
    FakeWin32Pipe,
    FakeWinError,
    PatchWin32,
    build_state,
    closed_pipe_handles,
    fake_backend_fixture,
    patch_win32_fixture,
    windows_platform_fixture,
)
from cmd_mox.unittests.test_ipc_deadline import _FakeClock


def _finished_thread() -> threading.Thread:
    """Return a thread that has already run to completion.

    Returns
    -------
    threading.Thread
        A started and joined thread.
    """
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


def test_dispose_handle_closes_through_the_injected_backend(
    patch_win32: PatchWin32,
) -> None:
    """Disposing of a client handle calls straight through to its backend."""
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()

    state._dispose_handle(handle)

    assert file_fake.closed == [handle], "handle was not closed"
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle) for call in trace] == [
        ("disconnect", handle),
        ("close", handle),
    ], "the client was closed before it was disconnected"


def test_cancel_overlapped_cancels_and_drains_the_same_operation(
    patch_win32: PatchWin32,
) -> None:
    """Cancellation and the drain identify one handle and one operation."""
    file_fake, _pipe_fake = patch_win32()
    state = build_state()
    handle = object()
    overlapped = object()

    state._cancel_overlapped(handle, overlapped)

    assert file_fake.cancel_calls == [(handle, overlapped)], "cancel lost identity"
    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the drain did not wait on the cancelled operation"
    )
    trace = typ.cast("FakeNamedPipeBackend", state._backend).trace
    assert [(call.operation, call.handle, call.overlapped) for call in trace] == [
        ("cancel", handle, overlapped),
        ("drain", handle, overlapped),
    ], "cancellation and its drain did not identify one operation"


def test_cancel_overlapped_suppresses_cancel_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing cancellation request still drains the pending operation."""
    file_fake, _pipe_fake = patch_win32()

    def fail_cancel(_handle: object, _overlapped: object) -> None:
        """Raise a backend error from the cancellation request."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "CancelIoEx", fail_cancel)
    state = build_state()
    handle = object()
    overlapped = object()

    state._cancel_overlapped(handle, overlapped)

    assert file_fake.overlapped_results == [(handle, overlapped, True)], (
        "the drain was skipped after a cancellation error"
    )


def test_cancel_overlapped_suppresses_drain_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing drain does not escape the cancelling thread."""
    file_fake, _pipe_fake = patch_win32()

    def fail_drain(
        _handle: object,
        _overlapped: object,
        _wait: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - mirrors pywin32's positional wait flag
    ) -> int:
        """Raise a backend error from the drain."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "GetOverlappedResult", fail_drain)

    build_state()._cancel_overlapped(object(), object())


def test_dispose_handle_suppresses_close_errors(
    patch_win32: PatchWin32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing close must not escape a worker thread."""
    file_fake, _pipe_fake = patch_win32()

    def fail_close(_handle: object) -> None:
        """Raise a backend error from the close."""
        raise FakeWinError(UNEXPECTED_WINERROR)

    monkeypatch.setattr(file_fake, "CloseHandle", fail_close)
    handle = object()

    build_state()._dispose_handle(handle)


def test_spawn_handler_thread_tracks_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spawned handler threads are tracked while they run."""
    state = build_state()
    seen: list[object] = []
    started = threading.Event()

    def handler(handle: object, _slot: object = None) -> None:
        """Record the handle and signal that the handler thread has run."""
        seen.append(handle)
        started.set()

    monkeypatch.setattr(state, "_handle_client", handler)
    handle = object()
    state._spawn_handler_thread(handle)

    assert started.wait(2.0), "handler thread never ran"
    assert seen == [handle], "handler received the wrong handle"
    assert len(state._get_active_threads()) == 1, "thread was not tracked"


def test_get_active_threads_returns_a_snapshot() -> None:
    """The active-thread accessor returns a copy of the tracked set."""
    state = build_state()
    thread = _finished_thread()
    state._client_threads.add(thread)

    snapshot = state._get_active_threads()
    snapshot.clear()

    assert state._get_active_threads() == [thread], "snapshot aliased internal state"


def test_state_initialises_its_clock_flags_and_lazy_stop_event(
    fake_backend: FakeNamedPipeBackend,
) -> None:
    """Construction installs the live clock and no Win32 stop handle yet."""
    state = build_state()

    assert state._clock is time.monotonic, "the deadline clock was not installed"
    assert state.startup_failed is False, "the startup flag must start false"

    handle = state._win32_stop_handle()

    assert isinstance(handle, FakeEventHandle), "no Win32 stop event was created"
    assert state._win32_stop_handle() is handle, "the stop event was recreated"
    assert fake_backend.event.events == [handle], "the backend created another event"
    [spec] = fake_backend.event.create_calls
    assert spec == (None, True, False, None), (
        "the stop event must be unnamed, manual-reset, and initially clear"
    )


@pytest.mark.parametrize(
    ("offset", "thread_count", "expected"),
    [(5.0, 0, True), (5.0, 1, True), (5.0, 2, True), (-1.0, 1, False)],
    ids=["no-threads", "one-joined", "all-joined", "deadline-passed"],
)
def test_join_threads_before(
    offset: float,
    thread_count: int,
    expected: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - parametrized expectation, not an API flag
) -> None:
    """All threads are joined unless the deadline expires part-way."""
    clock = _FakeClock(now=0.0)
    threads = [_finished_thread() for _ in range(thread_count)]

    result = join_threads_before(threads, clock() + offset, clock=clock)

    assert result is expected, "join completion decision mismatch"


def test_join_threads_before_expires_part_way_through_a_sweep() -> None:
    """A deadline spent by an earlier join abandons the remaining threads."""
    clock = _FakeClock(now=0.0)
    first = _finished_thread()
    second = _finished_thread()
    first_timeouts: list[float] = []

    def join_first(timeout: float) -> None:
        """Record the first budget and spend the whole deadline."""
        first_timeouts.append(timeout)
        clock.now = 5.0

    def join_second(_timeout: float) -> None:
        """Fail the test if the expired sweep joins another thread."""
        pytest.fail("joined a thread after the deadline expired")

    first.join = join_first  # type: ignore[method-assign, ty:invalid-assignment]
    second.join = join_second  # type: ignore[method-assign, ty:invalid-assignment]

    result = join_threads_before([first, second], 5.0, clock=clock)

    assert result is False, "the sweep continued past its deadline"
    assert first_timeouts == [5.0], "the first join did not receive the budget"


def test_join_clients_returns_without_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joining clients returns immediately when none are tracked."""
    state = build_state()
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let an extra sweep run with no clients."""
        calls.append(len(calls))
        assert len(calls) <= 2, "join_clients kept sweeping with no clients"
        return []

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    assert state.join_clients(5.0) is None, "join should return promptly"
    assert len(calls) == 1, "join_clients took more than one snapshot"


def test_join_clients_returns_when_deadline_already_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-positive timeout abandons the join without waiting."""
    state = build_state()
    state._client_threads.add(_finished_thread())
    real_snapshot = state._get_active_threads
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let the expired sweep run again."""
        calls.append(len(calls))
        assert len(calls) <= 2, "join_clients did not abandon the expired sweep"
        return real_snapshot()

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    assert state.join_clients(0.0) is None, "join should abandon on expiry"
    assert len(calls) == 1, "join_clients took more than one snapshot"
    assert real_snapshot(), "tracked threads should remain"


def test_join_clients_gives_up_when_a_thread_outlives_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow client thread exhausts the budget and the join is abandoned."""
    state = build_state()
    release = threading.Event()
    # Two blocked threads guarantee the first join exhausts the whole budget,
    # so the second join is abandoned rather than merely timing out.
    blockers = [threading.Thread(target=release.wait, daemon=True) for _ in range(2)]
    for blocker in blockers:
        blocker.start()
    state._client_threads.update(blockers)
    real_snapshot = state._get_active_threads
    calls: list[int] = []

    def snapshots() -> list[threading.Thread]:
        """Fail rather than let the sweep continue past its deadline."""
        calls.append(len(calls))
        assert len(calls) <= 3, "join_clients kept sweeping after the deadline"
        return real_snapshot()

    monkeypatch.setattr(state, "_get_active_threads", snapshots)

    try:
        state.join_clients(0.05)
    finally:
        release.set()
        for blocker in blockers:
            blocker.join(5.0)

    assert len(calls) == 1, "join_clients took more than one snapshot"
    assert len(real_snapshot()) == 2, "threads should remain tracked"


def test_join_clients_waits_for_threads_to_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The join loop exits once handler threads deregister themselves."""
    state = build_state()

    def handler(_handle: object, _slot: object = None) -> None:
        """Deregister the current thread so join_clients sees it finish."""
        with state._client_lock:
            state._client_threads.discard(threading.current_thread())

    monkeypatch.setattr(state, "_handle_client", handler)
    state._spawn_handler_thread(object())

    state.join_clients(5.0)

    assert not state._get_active_threads(), "client threads were not drained"


def test_join_clients_bounds_each_sweep_with_the_state_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every join uses the remaining budget, and the sweep stops at expiry."""
    state = build_state()
    clock = _FakeClock(now=0.0)
    state._clock = clock
    first = _finished_thread()
    second = _finished_thread()
    first_joins: list[float] = []
    second_joins: list[float] = []

    def join_first(timeout: float) -> None:
        """Record the first thread's budget and spend three seconds."""
        first_joins.append(timeout)
        clock.now += 3.0

    def join_second(timeout: float) -> None:
        """Record the second thread's budget and spend four seconds."""
        second_joins.append(timeout)
        clock.now += 4.0

    first.join = join_first  # type: ignore[method-assign, ty:invalid-assignment]
    second.join = join_second  # type: ignore[method-assign, ty:invalid-assignment]
    snapshots = [[first, second], [first], [first]]
    calls: list[int] = []

    def active_threads() -> list[threading.Thread]:
        """Return the next scripted snapshot, failing past the last one."""
        calls.append(len(calls))
        assert len(calls) <= len(snapshots), "join_clients ignored the deadline"
        return snapshots[len(calls) - 1]

    monkeypatch.setattr(state, "_get_active_threads", active_threads)

    state.join_clients(10.0)

    assert first_joins == [10.0, 3.0], "the first thread's budgets were wrong"
    assert second_joins == [7.0], "the second thread's budget was wrong"
    assert len(calls) == 3, "the sweep did not stop after the deadline"
