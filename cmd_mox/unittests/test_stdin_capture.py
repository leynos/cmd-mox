"""Unit tests for the bounded stdin capture strategies.

Covers the fast paths (terminal and in-memory streams), the tracked
fallback worker, and the POSIX polled and regular-file strategies. The
Windows handle strategy and its plan selection live in
``test_stdin_capture_windows.py``.
"""

from __future__ import annotations

import io
import os
import select
import threading
import types
import typing as typ

import pytest

from cmd_mox import _stdin_capture as capture
from cmd_mox import _stdin_system as stdin_system
from cmd_mox.errors import StdinTimeoutError
from cmd_mox.unittests._shim_test_support import _BufferedInput, _DescriptorStdin
from cmd_mox.unittests._stdin_capture_fakes import (
    _BlockingStream,
    _budgeted_poller_system,
    _Clock,
    _DescriptorStream,
    _ErrorPoller,
    _join_workers,
    _NeverReadyPoller,
    _NoFileno,
    _open_pipe_stream,
    _poller_system,
    _PollerOSError,
    _read,
    _ScriptedBufferedInput,
    _ScriptedChunks,
    _ScriptedPoller,
    _Stream,
    _StreamError,
    _system_with_completion_clock,
    _SystemDouble,
    _WindowsSystemDouble,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cmd_mox._stdin_system import StdinSystem

# --- TTY and in-memory fast paths -------------------------------------------


def test_tty_stdin_is_not_read() -> None:
    """A terminal stream is returned as empty without a read call."""
    stream = _Stream("unused", is_tty=True)
    assert _read(stream, 1.0, _Clock()) == "", "a tty should capture no stdin"
    assert stream.read_calls == 0, "a tty must not be read"


def test_string_io_is_read_without_a_worker() -> None:
    """An in-memory stream is read directly, even at a zero deadline."""
    assert _read(io.StringIO("payload"), 0.0, _Clock()) == "payload", (
        "an in-memory stream should be read directly at a zero deadline"
    )


# --- Fallback strategy ------------------------------------------------------


def test_missing_descriptor_reads_through_a_worker() -> None:
    """A stream without ``fileno`` is read on the fallback worker."""
    stream = _NoFileno("fallback data")
    assert _read(stream, 1.0, _Clock()) == "fallback data", (
        "the fallback should return the stream's text"
    )
    assert stream.read_calls == 1, "the fallback should read exactly once"


def test_selected_strategy_is_reported_before_the_read() -> None:
    """A failed capture still reports the strategy that was bounding it.

    Telemetry is emitted by the shim after the capture returns or raises, so
    the strategy must be observed at selection time rather than reconstructed
    from a successful result.
    """

    class _FailingStream(_Stream):
        """Stream whose direct read fails after the strategy is selected."""

        def read(self) -> str:
            """Fail the direct read after strategy selection.

            Raises
            ------
            _StreamError
                Always, to model a capture that fails after selection.
            """
            raise _StreamError("boom")

    selected: list[str] = []

    with pytest.raises(_StreamError):
        capture.read_stdin(
            typ.cast("capture._StdinStream", _FailingStream()),
            1.0,
            options=capture._CaptureOptions(
                clock=_Clock(),
                on_selected=selected.append,
            ),
            system=_budgeted_poller_system(),
        )

    assert selected == ["fallback"], (
        f"a failed capture did not report its strategy: {selected}"
    )


def test_unpollable_descriptor_falls_back() -> None:
    """A descriptor both pollers reject is read through the fallback worker."""
    system = _SystemDouble(create_poller_override=lambda _descriptor: None)
    stream = _DescriptorStream(0, data="unpollable")
    assert _read(stream, 1.0, _Clock(), system=system) == "unpollable", (
        "an unpollable descriptor should still yield its text"
    )
    assert stream.read_calls == 1, "the fallback should read exactly once"


class _PoisonedPoller:
    """Poller that rejects every registration, forcing the ``select`` probe."""

    def register(self, _descriptor: int, _mask: int) -> None:
        """Refuse the descriptor.

        Raises
        ------
        ValueError
            Always, so the first probe fails.
        """
        msg = "descriptor out of range"
        raise ValueError(msg)

    def poll(self, _timeout: int, /) -> list[tuple[int, int]]:
        """Never reached, because registration already failed.

        Returns
        -------
        list[tuple[int, int]]
            No events.
        """
        return []


def test_unselectable_descriptor_plan_falls_back() -> None:
    """A descriptor ``select`` cannot watch is read directly, not waited on.

    ``select.poll`` has no ``FD_SETSIZE`` limit but ``select.select`` does, so
    a high-numbered descriptor is rejected only when the select adapter is the
    fallback. Swallowing that ``ValueError`` would accept the probe and then
    wait on a poller that can never report readiness, turning a readable
    descriptor into a spurious timeout instead of a direct read.
    """

    def reject_select(
        _readables: object, _writables: object, _exceptables: object, _timeout: object
    ) -> tuple[list[int], list[int], list[int]]:
        """Simulate ``select()`` rejecting a descriptor outside its range."""
        msg = "filedescriptor out of range in select()"
        raise ValueError(msg)

    system = _poller_system(
        native_poll=_PoisonedPoller,
        select_call=reject_select,
    )
    stream = _DescriptorStream(0, data="unselectable")

    assert capture._plan_stdin(stream, system=system).strategy == "fallback", (
        "an unselectable descriptor must plan a direct read"
    )
    assert _read(stream, 0.05, _Clock(), system=system) == "unselectable", (
        "the fallback should still capture the stream's text"
    )


class _OverflowingEvent:
    """Event double whose wait mirrors CPython's timeout range check.

    A real :meth:`threading.Event.wait` raises :exc:`OverflowError` once its
    timeout exceeds :data:`threading.TIMEOUT_MAX`. Waiting for such a slice in
    a test would outlive the suite, so this double reproduces the rejection and
    advances a shared clock by each accepted slice instead.
    """

    def __init__(self, clock: _Clock) -> None:
        """Share *clock* with the test and start with no recorded waits."""
        self.clock = clock
        self.waits: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        """Record *timeout*, rejecting values CPython cannot schedule.

        Returns
        -------
        bool
            ``False``, because the blocked worker never sets the event.

        Raises
        ------
        OverflowError
            If *timeout* exceeds :data:`threading.TIMEOUT_MAX`.
        """
        if timeout is not None and timeout > threading.TIMEOUT_MAX:
            msg = "timestamp out of range for platform time_t"
            raise OverflowError(msg)
        assert timeout is not None, "the capture always waits with a timeout"
        self.waits.append(timeout)
        self.clock.now += timeout
        return False

    def set(self) -> None:
        """Accept the worker's completion signal without changing the wait."""


def test_worker_wait_is_sliced_at_the_platform_timeout_max() -> None:
    """A timeout beyond ``threading.TIMEOUT_MAX`` still ends in a diagnostic.

    ``CMOX_IPC_TIMEOUT`` accepts any finite positive float, but
    :meth:`threading.Event.wait` rejects a wait longer than
    :data:`threading.TIMEOUT_MAX`. The worker strategies wait on an event, so
    an unsliced wait would raise :exc:`OverflowError`, which the shim's stdin
    handler does not catch, instead of the bounded timeout diagnostic.
    """
    clock = _Clock()
    stream = _BlockingStream("never returned")
    event = _OverflowingEvent(clock)
    # Only the capture's completion event is replaced; the worker still runs
    # on a real thread, preserving its scheduling behaviour.
    system = _SystemDouble(event_factory=lambda: event)
    try:
        with pytest.raises(StdinTimeoutError):
            _read(stream, 1e10, clock, system=system)
    finally:
        stream.release.set()
        stream.finished.wait(5.0)

    assert event.waits, "the worker was never awaited"
    assert all(wait <= threading.TIMEOUT_MAX for wait in event.waits), (
        "a wait beyond the platform limit reached Event.wait"
    )
    assert len(event.waits) > 1, "a timeout beyond the limit was not sliced"


def test_fallback_timeout_discards_partial_input() -> None:
    """An expired fallback read raises instead of returning partial text."""
    stream = _BlockingStream("late data")
    try:
        with pytest.raises(StdinTimeoutError) as excinfo:
            _read(stream, 0.05, _Clock())
    finally:
        stream.release.set()
        stream.finished.wait(5.0)

    assert excinfo.value.timeout == pytest.approx(0.05), "the timeout was not recorded"
    assert "late data" not in str(excinfo.value), "partial input leaked"
    # The flag is a snapshot taken when the deadline expired: the fallback
    # worker cannot be interrupted, so it is still blocked at that moment.
    assert excinfo.value.worker_alive is True, "the blocked worker should live"
    assert stream.finished.is_set(), "releasing the stream did not end the worker"


def test_outstanding_workers_reports_live_workers_without_pruning() -> None:
    """The query reports live workers and leaves the registry untouched.

    Pruning while answering would make a read mutate process state, so the
    shim's shutdown check would change what a later reader observes. Finished
    entries are removed when the next worker registers instead.
    """
    stream = _BlockingStream("eventual")
    try:
        with pytest.raises(StdinTimeoutError) as excinfo:
            _read(stream, 0.05, _Clock())
        assert excinfo.value.worker_alive is True, "the blocked worker should live"
        live = capture.outstanding_workers()
        assert live, "the live worker was not registered"
    finally:
        stream.release.set()
        stream.finished.wait(5.0)

    for worker in live:
        worker.join(5.0)
    assert capture.outstanding_workers() == (), (
        "a finished worker was still reported as outstanding"
    )
    assert set(capture._WORKERS) >= set(live), (
        "the query pruned the registry instead of filtering its snapshot"
    )


def test_fallback_rereaises_worker_errors() -> None:
    """A stream error captured by the worker surfaces on the caller's thread."""

    class _FailingStream(_Stream):
        """Stream whose read always fails with a stream error."""

        def read(self) -> str:
            """Fail the read as a broken stream would.

            Raises
            ------
            _StreamError
                Always.
            """
            msg = "stream exploded"
            raise _StreamError(msg)

    with pytest.raises(_StreamError, match="stream exploded"):
        _read(_FailingStream(), 1.0, _Clock())


def test_fallback_completes_before_the_deadline() -> None:
    """Data available before the deadline is returned unchanged."""
    assert _read(_Stream("prompt data"), 1.0, _Clock()) == "prompt data", (
        "data available before the deadline must be returned unchanged"
    )


# --- Polled strategy --------------------------------------------------------


def test_expiry_exactly_at_the_deadline_raises() -> None:
    """A deadline that has just been reached is an expiry, not a wait."""
    with pytest.raises(StdinTimeoutError):
        _read(_DescriptorStream(0), 0.0, _Clock())


def test_polled_read_returns_data_before_the_deadline() -> None:
    """A pollable descriptor yields the text queued before the deadline."""
    with _open_pipe_stream(b"polled payload") as stream:
        assert (
            _read(stream, 5.0, _Clock(), system=_budgeted_poller_system())
            == "polled payload"
        ), "a pollable descriptor should yield the text queued for it"


def test_polled_read_does_not_advance_the_injected_clock() -> None:
    """The polled strategy consults the injected clock, not wall time."""
    clock = _Clock()
    with _open_pipe_stream(b"injected") as stream:
        assert (
            _read(stream, 1.0, clock, system=_budgeted_poller_system()) == "injected"
        ), "the polled read should return the piped text"
    assert clock.now == pytest.approx(0.0), "a fast read must not advance the clock"


def test_polled_read_preserves_newlines_on_posix() -> None:
    """Piped carriage returns survive on POSIX, matching ``TextIOWrapper``."""
    system = _budgeted_poller_system(windows=_WindowsSystemDouble(windows_flag=False))
    with _open_pipe_stream(b"first\r\nsecond\rthird") as stream:
        captured = _read(stream, 5.0, _Clock(), system=system)
        assert captured == "first\r\nsecond\rthird", (
            "POSIX capture must not translate carriage returns"
        )


def test_decoder_matches_text_wrapper_on_windows() -> None:
    """Windows decoding translates newlines exactly as ``TextIOWrapper`` does."""
    payload = b"a\r\nb\rc\n"
    with io.TextIOWrapper(
        io.BytesIO(payload), encoding="utf-8", errors="strict"
    ) as reference:
        expected = reference.read()
    decoded = capture._stdin_decoder(_Stream(), translate_newlines=True).decode(payload)
    assert decoded == expected, "Windows capture decoding diverged from TextIOWrapper"


def test_decoder_preserves_newlines_off_windows() -> None:
    """POSIX decoding keeps carriage returns, matching ``TextIOWrapper``."""
    decoded = capture._stdin_decoder(_Stream(), translate_newlines=False).decode(
        b"a\r\nb\rc\n"
    )
    assert decoded == "a\r\nb\rc\n", "POSIX decoding must preserve carriage returns"


def test_decoder_uses_stream_encoding_for_non_ascii() -> None:
    """Non-ASCII text decodes with the stream's declared encoding."""
    decoded = capture._stdin_decoder(_Stream(), translate_newlines=False).decode(
        "\N{EURO SIGN}".encode()
    )
    assert decoded == "\N{EURO SIGN}", (
        "non-ASCII text did not decode with the stream encoding"
    )


def test_poll_error_propagates() -> None:
    """A failure from the poller surfaces as the original exception."""
    stream = _DescriptorStream(0)
    clock = _Clock()
    context = capture._PollContext(0, _ErrorPoller(), 1.0, 1.0, clock)
    plan = capture._Plan("poll", descriptor=0, poller=_ErrorPoller())
    with pytest.raises(_PollerOSError):
        capture._read_raw_polled(
            capture._Capture(stream, 1.0, 1.0, clock, plan), context
        )


def test_buffered_strategy_reads_through_eof() -> None:
    """A stream exposing a buffered reader uses the buffered strategy."""
    with _open_pipe_stream(b"buffered payload") as stream:
        read_chunk = getattr(getattr(stream, "buffer", None), "read1", None)
        assert callable(read_chunk), (
            "the fixture must expose a buffered reader for this strategy"
        )
        assert (
            _read(stream, 5.0, _Clock(), system=_budgeted_poller_system())
            == "buffered payload"
        ), "the buffered strategy should yield the piped text"


# --- Regular-file strategy --------------------------------------------------


def test_regular_file_strategy_is_selected(tmp_path: Path) -> None:
    """A regular file behind a pollable descriptor reads through the worker."""
    system = _SystemDouble(windows=_WindowsSystemDouble(windows_flag=False))
    path = tmp_path / "input.txt"
    path.write_text("file data", encoding="utf-8")
    with path.open(encoding="utf-8") as stream:
        assert capture._plan_stdin(stream, system=system).strategy == "regular", (
            "a regular file should read through the worker"
        )
        assert _read(stream, 5.0, _Clock(), system=system) == "file data", (
            "the regular-file strategy should return the file contents"
        )


def test_regular_file_timeout_reports_expiry(tmp_path: Path) -> None:
    """A stalled regular-file read expires at the shared deadline."""
    stall = threading.Event()

    def stalled_read(_descriptor: int, _size: int) -> bytes:
        """Block until released, then report EOF as ``os.read`` would.

        Returns
        -------
        bytes
            Empty bytes, the signal a reader sees at end-of-file.
        """
        stall.wait(5.0)
        return b""

    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        read_override=stalled_read,
    )
    path = tmp_path / "input.txt"
    path.write_text("never read", encoding="utf-8")
    try:
        with path.open(encoding="utf-8") as stream, pytest.raises(StdinTimeoutError):
            _read(stream, 0.05, _Clock(), system=system)
    finally:
        stall.set()


# --- Worker completion boundary ---------------------------------------------


def _fallback_capture(
    clock: _Clock, *, system: StdinSystem = stdin_system.SYSTEM_STDIN
) -> capture._Capture:
    """Build a capture that reads a no-descriptor stream on a worker.

    Returns
    -------
    capture._Capture
        Capture whose plan selects the fallback worker.
    """
    return capture._Capture(
        stream=_Stream("boundary"),
        timeout=1.0,
        deadline=1.0,
        clock=clock,
        plan=capture._Plan("fallback"),
        system=system,
    )


def _regular_file_capture(
    clock: _Clock, *, system: StdinSystem = stdin_system.SYSTEM_STDIN
) -> tuple[capture._Capture, int]:
    """Build a capture over a pipe primed with data and already at EOF.

    Returns
    -------
    tuple[capture._Capture, int]
        The capture plus the read descriptor the test must close.
    """
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"boundary")
    os.close(write_fd)
    return (
        capture._Capture(
            stream=_DescriptorStream(read_fd),
            timeout=1.0,
            deadline=1.0,
            clock=clock,
            plan=capture._Plan("regular", descriptor=read_fd),
            system=system,
        ),
        read_fd,
    )


@pytest.mark.parametrize("strategy", ["fallback", "regular"])
@pytest.mark.parametrize(
    ("advance", "is_late"),
    [(0.5, False), (1.0, True), (2.0, True)],
    ids=["before", "at", "after"],
)
def test_worker_strategies_reject_late_completion(
    strategy: str,
    advance: float,
    *,
    is_late: bool,
) -> None:
    """A worker result observed at or after the deadline is a timeout.

    The waiting thread can resume after the deadline even though the stream
    finished in time, so each worker strategy must recheck the clock rather
    than trust that a set event means an in-budget read. Completion exactly at
    the deadline is late, matching the polled reader.
    """
    clock = _Clock()
    system = _system_with_completion_clock(clock, advance)
    read_fd: int | None = None
    if strategy == "fallback":
        worker_capture = _fallback_capture(clock, system=system)
        read_worker = capture._read_fallback
    else:
        worker_capture, read_fd = _regular_file_capture(clock, system=system)
        read_worker = capture._read_regular_file
    try:
        if is_late:
            with pytest.raises(StdinTimeoutError):
                read_worker(worker_capture)
        else:
            assert read_worker(worker_capture) == "boundary", (
                "an in-budget worker result should be returned"
            )
    finally:
        if read_fd is not None:
            os.close(read_fd)


# --- Strategy planning ------------------------------------------------------


def test_plan_selects_fallback_for_unsupported_stream() -> None:
    """A stream with no descriptor has no pollable strategy."""
    system = _SystemDouble(windows=_WindowsSystemDouble(windows_flag=False))
    assert capture._plan_stdin(_NoFileno(), system=system).strategy == "fallback", (
        "a descriptorless stream should use the fallback worker"
    )


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_selects_poll_for_a_pipe() -> None:
    """A pipe descriptor is polled rather than read blindly."""
    read_fd, write_fd = os.pipe()
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert plan.strategy == "poll", "a pipe should be polled"
    assert plan.descriptor == read_fd, "the wrong descriptor was recorded"


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_treats_an_unstattable_descriptor_as_pollable() -> None:
    """A descriptor whose status cannot be read is polled, not worked."""
    read_fd, write_fd = os.pipe()
    # A rejected status query must leave the descriptor on the polled path it
    # already accepted rather than moving it onto a worker for no reason.
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        regular_file_override=False,
    )
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd), system=system)
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert plan.strategy == "poll", "an unstattable descriptor should be polled"


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_treats_a_raising_status_query_as_pollable() -> None:
    """An injected status query that raises keeps the polled strategy."""

    def raise_status_error(_descriptor: int) -> bool:
        """Raise the failure a status query lets escape."""
        msg = "status unavailable"
        raise OSError(msg)

    read_fd, write_fd = os.pipe()
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        regular_file_override=raise_status_error,
    )
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd), system=system)
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert plan.strategy == "poll", "a raising status query should be polled"


# --- Scripted polled reads --------------------------------------------------

_READY = [(0, select.POLLIN)]


def _polled_capture(
    stream: object,
    *,
    plan: capture._Plan,
    clock: _Clock,
    system: StdinSystem = stdin_system.SYSTEM_STDIN,
    timeout: float = 1.0,
    deadline: float = 1.0,
) -> capture._Capture:
    """Build a polled capture over *stream* for a scripted read.

    Returns
    -------
    capture._Capture
        Capture bound to *stream*, *plan*, *clock* and *system*.
    """
    return capture._Capture(
        typ.cast("capture._StdinStream", stream),
        timeout,
        deadline,
        clock,
        plan,
        system,
    )


def test_buffered_read_waits_once_per_chunk() -> None:
    """Every buffered chunk is preceded by exactly one readiness wait."""
    clock = _Clock()
    poller = _ScriptedPoller(events=list(_READY))
    buffered = _ScriptedBufferedInput([b"first", b"second", b""])
    stream = _DescriptorStdin(0, buffer=buffered)

    result = capture._read_polled(
        _polled_capture(
            stream,
            plan=capture._Plan("poll", descriptor=0, poller=poller),
            clock=clock,
        )
    )

    assert result == "firstsecond", "the buffered chunks were not decoded in order"
    assert len(buffered.sizes) == 3, "the reader did not stop at the EOF chunk"
    assert buffered.sizes == [capture._POLL_CHUNK] * 3, (
        "the buffered reader asked for the wrong chunk size"
    )
    assert poller.timeouts == [1_000] * 3, (
        "each chunk must be preceded by one readiness wait for the remaining deadline"
    )


def test_buffered_temporary_empty_results_wait_between_reads() -> None:
    """A no-progress read waits again instead of ending the capture."""
    clock = _Clock()
    poller = _ScriptedPoller(events=list(_READY))
    buffered = _ScriptedBufferedInput([
        None,
        BlockingIOError("no progress"),
        b"payload",
        b"",
    ])
    stream = _DescriptorStdin(0, buffer=buffered)

    result = capture._read_polled(
        _polled_capture(
            stream,
            plan=capture._Plan("poll", descriptor=0, poller=poller),
            clock=clock,
        )
    )

    assert result == "payload", "a temporary empty result lost the following chunk"
    assert len(buffered.sizes) == 4, "the reader did not consume exactly its script"
    # One wait opens each of the four iterations; the two no-progress results
    # add one wait each inside the chunk reader.
    assert len(poller.timeouts) == 6, (
        "each temporary empty result must wait once before the next read"
    )


def test_raw_polled_reads_the_plan_descriptor() -> None:
    """A stream without a buffered reader reads its plan descriptor directly."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(7, select.POLLIN)])
    reader = _ScriptedChunks([b"raw", b""])
    system = _SystemDouble(read_override=reader)
    stream = _DescriptorStream(7, data="unused")
    context = capture._PollContext(7, poller, 1.0, 1.0, clock)

    result = capture._read_raw_polled(
        _polled_capture(
            stream,
            plan=capture._Plan("poll", descriptor=7, poller=poller),
            clock=clock,
            system=system,
        ),
        context,
    )

    assert result == "raw", "the raw polled reader lost its bytes"
    assert reader.sources == [7, 7], "the raw reader used the wrong descriptor"
    assert reader.sizes == [capture._POLL_CHUNK] * 2, (
        "the raw reader asked for the wrong chunk size"
    )


def test_polled_reads_prefer_the_buffered_reader() -> None:
    """A callable buffered reader is used instead of the raw descriptor."""

    def fail_read(_descriptor: int, _size: int) -> bytes:
        """Fail if the raw descriptor is read."""
        msg = "the raw reader must not run for a buffered stream"
        raise AssertionError(msg)

    buffered = _ScriptedBufferedInput([b"buffered", b""])
    stream = _DescriptorStdin(0, buffer=buffered)

    result = capture._read_polled(
        _polled_capture(
            stream,
            plan=capture._Plan(
                "poll",
                descriptor=0,
                poller=_ScriptedPoller(events=list(_READY)),
            ),
            clock=_Clock(),
            system=_SystemDouble(read_override=fail_read),
        )
    )

    assert result == "buffered", "the buffered reader did not supply the text"
    assert buffered.sizes == [capture._POLL_CHUNK] * 2, (
        "the buffered reader was not called once per chunk"
    )


@pytest.mark.parametrize(
    "buffer",
    [
        pytest.param(None, id="absent"),
        pytest.param(types.SimpleNamespace(read1=None), id="not-callable"),
    ],
)
def test_polled_uses_raw_reads_without_a_callable_read1(
    buffer: object,
) -> None:
    """A missing or non-callable ``read1`` keeps the raw descriptor reader."""
    reader = _ScriptedChunks([b"raw", b""])
    stream = _DescriptorStdin(0, buffer=typ.cast("_BufferedInput | None", buffer))

    result = capture._read_polled(
        _polled_capture(
            stream,
            plan=capture._Plan(
                "poll",
                descriptor=0,
                poller=_ScriptedPoller(events=list(_READY)),
            ),
            clock=_Clock(),
            system=_SystemDouble(read_override=reader),
        )
    )

    assert result == "raw", "the raw reader did not run without a callable read1"
    assert reader.sources == [0, 0], "the raw reader used the wrong descriptor"


@pytest.mark.parametrize("missing", ["descriptor", "poller", "both"])
def test_polled_falls_back_without_a_complete_context(missing: str) -> None:
    """An incomplete poll plan reads the stream directly instead of polling."""
    poller = None if missing in {"poller", "both"} else _ScriptedPoller()
    descriptor = None if missing in {"descriptor", "both"} else 7
    stream = _DescriptorStream(7, data="fallback")

    result = capture._read_polled(
        _polled_capture(
            stream,
            plan=capture._Plan("poll", descriptor=descriptor, poller=poller),
            clock=_Clock(),
        )
    )

    assert result == "fallback", "an incomplete poll plan did not fall back"
    assert stream.read_calls == 1, "the fallback should read exactly once"
    if poller is not None:
        assert poller.timeouts == [], "the fallback must not wait for readiness"


def test_regular_file_falls_back_without_a_descriptor() -> None:
    """A regular plan without a descriptor reads the stream directly."""
    stream = _DescriptorStream(7, data="fallback")
    worker_capture = capture._Capture(
        stream,
        1.0,
        1.0,
        _Clock(),
        capture._Plan("regular"),
    )

    assert capture._read_regular_file(worker_capture) == "fallback", (
        "a descriptorless regular plan did not fall back"
    )
    assert stream.read_calls == 1, "the fallback should read exactly once"


# --- Capture plan and worker spec fields ------------------------------------


def test_plan_for_a_descriptorless_stream_records_only_the_strategy() -> None:
    """The fallback plan carries no descriptor, poller or handle."""
    system = _SystemDouble(windows=_WindowsSystemDouble(windows_flag=False))

    assert capture._plan_stdin(_NoFileno(), system=system) == capture._Plan(
        "fallback"
    ), "the fallback plan should record only its strategy"


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_for_a_pipe_records_its_poller() -> None:
    """The polled plan records the descriptor and the poller that accepted it."""
    system = _SystemDouble(windows=_WindowsSystemDouble(windows_flag=False))
    read_fd, write_fd = os.pipe()
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd), system=system)
    finally:
        os.close(read_fd)
        os.close(write_fd)

    assert plan.strategy == "poll", "a pipe should be polled"
    assert plan.descriptor == read_fd, "the wrong descriptor was recorded"
    assert plan.poller is not None, "the polled plan lost its poller"
    assert plan.handle is None, "a POSIX plan must not record a Windows handle"


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_for_a_regular_file_records_its_descriptor() -> None:
    """The regular plan records the descriptor and no poller or handle."""
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        regular_file_override=True,
    )
    read_fd, write_fd = os.pipe()
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd), system=system)
    finally:
        os.close(read_fd)
        os.close(write_fd)

    assert plan == capture._Plan("regular", descriptor=read_fd), (
        "the regular plan should record only its descriptor"
    )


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


def test_poll_context_records_every_capture_field() -> None:
    """The poll context carries the plan descriptor, poller and deadline."""
    poller = _ScriptedPoller()
    clock = _Clock()
    polled_capture = capture._Capture(
        _Stream("unused"),
        1.5,
        2.5,
        clock,
        capture._Plan("poll", descriptor=9, poller=poller),
    )

    assert capture._poll_context(polled_capture) == capture._PollContext(
        descriptor=9,
        poller=poller,
        timeout=1.5,
        deadline=2.5,
        clock=clock,
    ), "the poll context did not carry every capture field"


# --- Readiness waits --------------------------------------------------------


def test_wait_for_readiness_returns_on_a_ready_event() -> None:
    """A ready descriptor returns after waiting for the remaining deadline."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(3, select.POLLIN)])

    capture._wait_for_readiness(capture._PollContext(3, poller, 0.25, 1.0, clock))

    assert poller.timeouts == [1_000], (
        "the readiness wait did not use the remaining deadline in milliseconds"
    )


def test_wait_for_readiness_uses_the_remaining_deadline() -> None:
    """The wait is bounded by the deadline remaining at the injected clock."""
    clock = _Clock(now=0.5)
    poller = _ScriptedPoller(events=[(3, select.POLLIN)])

    capture._wait_for_readiness(capture._PollContext(3, poller, 1.0, 1.0, clock))

    assert poller.timeouts == [500], "the readiness wait ignored the time already spent"


def test_wait_for_readiness_expires_after_the_deadline() -> None:
    """Readiness observed at the deadline is an expiry, not a success."""
    clock = _Clock()
    poller = _NeverReadyPoller(clock, advance=1.0)

    with pytest.raises(StdinTimeoutError) as excinfo:
        capture._wait_for_readiness(capture._PollContext(9, poller, 0.25, 1.0, clock))

    assert excinfo.value.timeout == pytest.approx(0.25), (
        "the configured timeout was not recorded"
    )
    assert excinfo.value.worker_alive is False, (
        "a polled timeout cannot leave a reader worker behind"
    )
    assert poller.timeouts == [1_000], "the deadline was not awaited once"


def test_wait_for_readiness_expires_without_polling_at_the_deadline() -> None:
    """A deadline already reached raises before the poller is consulted."""
    clock = _Clock(now=1.0)
    poller = _ScriptedPoller(events=[(9, select.POLLIN)])

    with pytest.raises(StdinTimeoutError) as excinfo:
        capture._wait_for_readiness(capture._PollContext(9, poller, 0.5, 1.0, clock))

    assert excinfo.value.timeout == pytest.approx(0.5), (
        "the configured timeout was not recorded"
    )
    assert excinfo.value.worker_alive is False, (
        "a polled timeout cannot leave a reader worker behind"
    )
    assert poller.timeouts == [], "an expired deadline still waited for readiness"


def test_wait_for_readiness_keeps_a_one_millisecond_remainder() -> None:
    """A one-millisecond remainder polls for exactly one tick."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(9, select.POLLIN)])

    capture._wait_for_readiness(capture._PollContext(9, poller, 1.0, 0.001, clock))

    assert poller.timeouts == [1], (
        "a one-millisecond remainder must not round up to two ticks"
    )


def test_wait_for_readiness_caps_the_poll_timeout() -> None:
    """A long remainder is capped at the largest timeout ``poll`` accepts."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(9, select.POLLIN)])

    capture._wait_for_readiness(capture._PollContext(9, poller, 1e9, 1e9, clock))

    assert poller.timeouts == [capture.MAX_POLL_TIMEOUT_MS], (
        "the readiness wait exceeded the poll API's millisecond range"
    )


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


def test_pollable_stream_reports_the_polled_strategy() -> None:
    """The observer sees the strategy that actually bounds the stream."""
    selected: list[str] = []
    with _open_pipe_stream(b"observed") as stream:
        result = capture.read_stdin(
            typ.cast("capture._StdinStream", stream),
            5.0,
            options=capture._CaptureOptions(
                clock=_Clock(),
                on_selected=selected.append,
            ),
            system=_budgeted_poller_system(),
        )

    assert result == "observed", "the polled capture lost its text"
    assert selected == ["poll"], "a pollable stream must report the polled strategy"


@pytest.mark.parametrize("strategy", ["buffered", "raw"])
def test_polled_decode_translates_newlines_on_windows(strategy: str) -> None:
    """Polled decoding follows the injected Windows newline rule."""
    payload = b"first\r\nsecond\rthird"
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=True),
        read_override=_ScriptedChunks([payload, b""]),
    )
    plan = capture._Plan(
        "poll", descriptor=0, poller=_ScriptedPoller(events=list(_READY))
    )
    stream: object
    if strategy == "buffered":
        stream = _DescriptorStdin(0, buffer=_ScriptedBufferedInput([payload, b""]))
    else:
        stream = _DescriptorStream(0)

    result = capture._read_polled(
        _polled_capture(stream, plan=plan, clock=_Clock(), system=system)
    )

    assert result == "first\nsecond\nthird", (
        "polled decoding did not apply the Windows newline translation"
    )


@pytest.mark.parametrize("strategy", ["buffered", "raw"])
def test_polled_decode_uses_the_stream_encoding(strategy: str) -> None:
    """Polled decoding uses the stream's declared encoding."""
    payload = "café".encode("latin-1")
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        read_override=_ScriptedChunks([payload, b""]),
    )
    plan = capture._Plan(
        "poll", descriptor=0, poller=_ScriptedPoller(events=list(_READY))
    )
    stream: _DescriptorStdin | _DescriptorStream
    if strategy == "buffered":
        stream = _DescriptorStdin(0, buffer=_ScriptedBufferedInput([payload, b""]))
    else:
        stream = _DescriptorStream(0)
    stream.encoding = "latin-1"

    result = capture._read_polled(
        _polled_capture(stream, plan=plan, clock=_Clock(), system=system)
    )

    assert result == "café", "polled decoding ignored the stream encoding"


def test_regular_file_decode_translates_newlines_on_windows() -> None:
    """Regular-file decoding follows the injected Windows newline rule."""
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=True),
        read_override=_ScriptedChunks([b"first\r\nsecond\rthird", b""]),
    )
    worker_capture = capture._Capture(
        _DescriptorStream(0),
        1.0,
        1.0,
        _Clock(),
        capture._Plan("regular", descriptor=0),
        system,
    )

    assert capture._read_regular_file(worker_capture) == "first\nsecond\nthird", (
        "regular-file decoding did not apply the Windows newline translation"
    )
