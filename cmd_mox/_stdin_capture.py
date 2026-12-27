"""Capture a command shim's stdin under one monotonic capture deadline.

The shim must never wait on stdin for longer than ``CMOX_IPC_TIMEOUT``. Capture
starts its own deadline when :func:`read_stdin` is entered; the shim's IPC
exchange runs against a separate deadline anchored where the shim starts. How
the capture deadline can be enforced depends on what the host exposes:

``poll``
    A POSIX descriptor that both ``select.poll`` and ``select.select`` accept.
    Readiness is awaited with the remaining deadline, so no read ever blocks.
``regular``
    A POSIX descriptor backed by a regular file, such as a redirected input
    file. Readiness polling cannot bound a file read, so the read runs on a
    daemon worker.
``win32``
    A Windows handle reachable through ``msvcrt.get_osfhandle``. ``ReadFile``
    blocks until data or EOF, so it runs on a daemon worker that is interrupted
    with ``CancelSynchronousIo`` when the deadline expires.
``fallback``
    Anything else: a stream without a descriptor, a descriptor neither poller
    accepts, or a Windows stream whose handle cannot be resolved. A daemon
    worker performs the plain text read and is tracked until it finishes.

Expiry always raises :class:`cmd_mox.errors.StdinTimeoutError`. Partial input
is discarded rather than returned, because a truncated body would be presented
to the command as if the caller had really sent it. Text read through a
descriptor or a Windows handle is decoded with the stream's own encoding and
error handler, and universal-newline translation follows the host, matching
``TextIOWrapper.read``.

The worker registry in :func:`outstanding_workers` exists for the script entry
point. A fallback worker cannot be interrupted, so the only safe way to let the
process exit without leaving it behind is :func:`os._exit` once the diagnostic
has been flushed.

Examples
--------
``stdin_text = read_stdin(sys.stdin, timeout)``
"""

# pylint: disable=too-many-lines  # the platform strategies share one capture module

from __future__ import annotations

import codecs
import dataclasses
import io
import math
import threading
import time
import typing as typ
from functools import partial

from cmd_mox import _bounded_thread
from cmd_mox._stdin_system import SYSTEM_STDIN, StdinSystem, _Poller
from cmd_mox.errors import StdinTimeoutError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Largest single wait ``poll`` accepts, in milliseconds, as ``int`` ticks.
MAX_POLL_TIMEOUT_MS: typ.Final[int] = 2_147_483_647
#: Chunk size for raw descriptor and Windows handle reads.
_READ_CHUNK: typ.Final[int] = 64 * 1024
#: Chunk size for buffered and polled reads, matching ``BufferedReader.read1``.
_POLL_CHUNK: typ.Final[int] = 8 * 1024
#: ``ReadFile`` reports a closed pipe through this ``winerror`` value.
_ERROR_BROKEN_PIPE: typ.Final[int] = 109
#: Bounded wait for a cancelled Windows reader to unwind.
_CANCEL_GRACE: typ.Final[float] = 1.0

type _MonotonicClock = cabc.Callable[[], float]
type _Strategy = typ.Literal["win32", "regular", "poll", "fallback"]
type _StrategyObserver = cabc.Callable[[_Strategy], None]
type _Abandon = cabc.Callable[[threading.Thread], None]

_WORKER_LOCK = threading.Lock()
_WORKERS: list[threading.Thread] = []


class _StdinStream(typ.Protocol):
    """Minimal text stream interface used by the capture strategies.

    ``fileno`` is deliberately absent: in-memory streams do not have one, and
    the strategies that need a descriptor resolve it dynamically.
    """

    @property
    def encoding(self) -> str | None:
        """Text encoding used by the stream."""

    @property
    def errors(self) -> str | None:
        """Error handler used by the stream's decoder."""

    def read(self) -> str:
        """Read text directly when the stream cannot be bounded."""


class _DescribedStream(typ.Protocol):
    """Stream that can expose the descriptor behind its text interface."""

    def fileno(self) -> int:
        """Return the stream's file descriptor."""


@dataclasses.dataclass(frozen=True, slots=True)
class _PollPlan:
    """A pollable descriptor and its selected poller."""

    descriptor: int
    poller: _Poller
    strategy: typ.Literal["poll"] = dataclasses.field(default="poll", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class _RegularPlan:
    """A regular-file descriptor read by a bounded worker."""

    descriptor: int
    strategy: typ.Literal["regular"] = dataclasses.field(default="regular", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class _Win32Plan:
    """A Windows handle and the modules resolved while planning."""

    handle: object
    modules: tuple[object, object, object]
    strategy: typ.Literal["win32"] = dataclasses.field(default="win32", init=False)


@dataclasses.dataclass(frozen=True, slots=True)
class _FallbackPlan:
    """A stream that requires a bounded plain-text reader worker."""

    strategy: typ.Literal["fallback"] = dataclasses.field(
        default="fallback", init=False
    )


type _Plan = _PollPlan | _RegularPlan | _Win32Plan | _FallbackPlan


@dataclasses.dataclass(frozen=True, slots=True)
class _Capture:
    """Everything one bounded capture needs, chosen once up front."""

    stream: _StdinStream
    timeout: float
    deadline: float
    clock: _MonotonicClock
    plan: _Plan
    system: StdinSystem = SYSTEM_STDIN


@dataclasses.dataclass(frozen=True, slots=True)
class _PollContext:
    """Descriptor, poller and shared deadline for one polled read."""

    descriptor: int
    poller: _Poller
    timeout: float
    deadline: float
    clock: _MonotonicClock


@dataclasses.dataclass(frozen=True, slots=True)
class _WorkerSpec:
    """Deadline and abandonment policy for one daemon reader worker."""

    name: str
    timeout: float
    deadline: float
    clock: _MonotonicClock
    abandon: _Abandon
    system: StdinSystem = SYSTEM_STDIN


@dataclasses.dataclass(frozen=True, slots=True)
class _CaptureOptions:
    """Injected time source and strategy observer for one bounded capture.

    The two capture instrumentation seams travel together so
    :func:`read_stdin` keeps its small public call shape while the
    operating-system and process seam stays an explicit ``system`` keyword.
    """

    clock: _MonotonicClock = time.monotonic
    on_selected: _StrategyObserver | None = None


_DEFAULT_CAPTURE_OPTIONS: typ.Final[_CaptureOptions] = _CaptureOptions()


def outstanding_workers() -> tuple[threading.Thread, ...]:
    """Return the reader workers still blocked after their deadline.

    The registry is pruned only when a worker registers, so a finished entry
    can remain in it. Filtering the snapshot here keeps this query free of
    observable side effects: asking who is still running must not change what
    a later reader sees.

    Returns
    -------
    tuple[threading.Thread, ...]
        Live daemon workers abandoned by earlier captures.
    """
    with _WORKER_LOCK:
        return tuple(worker for worker in _WORKERS if worker.is_alive())


def _register_worker(worker: threading.Thread) -> None:
    """Record *worker* while it is still alive, pruning finished entries."""
    with _WORKER_LOCK:
        _WORKERS[:] = [
            existing
            for existing in _WORKERS
            if existing is not worker and existing.is_alive()
        ]
        if worker.is_alive():
            _WORKERS.append(worker)


def read_stdin(
    stream: _StdinStream,
    timeout: float,
    *,
    options: _CaptureOptions = _DEFAULT_CAPTURE_OPTIONS,
    system: StdinSystem = SYSTEM_STDIN,
) -> str:
    """Read *stream* through EOF, giving up after *timeout* seconds.

    Parameters
    ----------
    stream:
        Text stream to capture. The shim excludes interactive streams before
        calling this reader.
    timeout:
        Deadline in seconds, measured from the start of the capture. The shim
        passes what start-up left of the deadline it anchored from
        ``CMOX_IPC_TIMEOUT``.
    options:
        Clock and strategy observer for this capture. The default uses the
        monotonic clock and reports no strategy; tests inject a fake clock or
        observer here.
    system:
        Operating-system and process operations for this capture. Defaults to
        the stateless production system; tests inject a double here rather
        than replacing ``os``, ``select`` or ``threading``.

    Returns
    -------
    str
        The decoded text, empty for empty input.

    Notes
    -----
    :class:`cmd_mox.errors.StdinTimeoutError` means the deadline expired before
    EOF and the partial input was discarded. I/O and decoding failures
    propagate from whichever read strategy ran; the shim reports them through
    its own bounded diagnostic.
    """
    # The deadline is computed once and shared by every step below, so a slow
    # stream cannot accumulate a fresh budget per chunk.
    deadline = options.clock() + timeout
    if isinstance(stream, io.StringIO):
        # In-memory streams cannot block, so no worker or deadline is needed.
        return stream.read()
    plan = _plan_stdin(stream, system=system)
    if options.on_selected is not None:
        options.on_selected(plan.strategy)
    capture = _Capture(stream, timeout, deadline, options.clock, plan, system)
    match capture.plan:
        case _Win32Plan():
            return _read_win32(capture)
        case _RegularPlan():
            return _read_regular_file(capture)
        case _PollPlan():
            return _read_polled(capture)
        case _FallbackPlan():
            return _read_fallback(capture)


def _plan_stdin(stream: _StdinStream, *, system: StdinSystem = SYSTEM_STDIN) -> _Plan:
    """Choose the bounded read strategy for *stream*.

    Returns
    -------
    _Plan
        The selected strategy with the descriptor, poller or handle it needs.
    """
    windows = system.windows
    if windows.is_windows:
        handle = windows.stdin_handle(stream)
        # Require the pywin32 modules too: without them the read degrades to
        # the fallback worker, and the plan must name the strategy that runs.
        if handle and (modules := windows.modules()) is not None:
            return _Win32Plan(handle=handle, modules=modules)
        return _FallbackPlan()
    try:
        descriptor = _stream_descriptor(stream)
    except (AttributeError, OSError, ValueError):
        # In-memory and test-double streams have no descriptor to wait on.
        return _FallbackPlan()
    poller = system.create_poller(descriptor)
    if poller is None:
        return _FallbackPlan()
    try:
        is_regular = system.is_regular_file(descriptor)
    except OSError:
        # The protocol asks implementations to report ``False`` rather than
        # raise, but a pollable descriptor must not fail the capture when one
        # lets the failure escape. Treat it as not-regular so the descriptor
        # keeps the polled read that already accepted it.
        is_regular = False
    if is_regular:
        return _RegularPlan(descriptor=descriptor)
    return _PollPlan(descriptor=descriptor, poller=poller)


def _stream_descriptor(stream: _StdinStream) -> int:
    """Return the descriptor behind *stream*.

    Returns
    -------
    int
        The stream's file descriptor.

    Notes
    -----
    A stream that, like an in-memory test double, has no ``fileno`` raises
    ``AttributeError`` from the cast dereference; callers treat that as a
    missing descriptor.
    """
    return typ.cast("_DescribedStream", stream).fileno()


def _stdin_decoder(
    stream: _StdinStream, *, translate_newlines: bool
) -> io.IncrementalNewlineDecoder:
    """Build a decoder using the supplied stream's text settings.

    Parameters
    ----------
    stream:
        Stream supplying the encoding and error handler.
    translate_newlines:
        Whether universal-newline translation follows Windows rules. The
        capture strategies pass the host flag from their injected system.

    Returns
    -------
    io.IncrementalNewlineDecoder
        Decoder configured for the stream's encoding and newline translation,
        matching ``TextIOWrapper.read``.
    """
    encoding = getattr(stream, "encoding", None) or "utf-8"
    errors = getattr(stream, "errors", None) or "strict"
    return io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder(encoding)(errors=errors),
        translate=translate_newlines,
    )


def _decode_until_eof(
    decoder: io.IncrementalNewlineDecoder, chunks: cabc.Iterable[bytes]
) -> str:
    """Decode non-empty byte chunks and flush the decoder at EOF."""
    decoded = [decoder.decode(chunk) for chunk in chunks]
    decoded.append(decoder.decode(b"", final=True))
    return "".join(decoded)


def _worker_value[T](outcome: dict[str, object]) -> T:
    """Return the worker's value, re-raising any error it captured.

    Returns
    -------
    T
        The value returned by the abandoned worker.

    Raises
    ------
    BaseException
        Whatever the worker captured, re-raised on the caller's thread.
    """  # ruff: ignore[extraneous-docstring-exception] - the stored worker-thread exception is re-raised verbatim and stays caller-visible
    error = outcome.get("error")
    if isinstance(error, BaseException):
        raise error
    return typ.cast("T", outcome.get("value"))


def _await_worker[T](func: cabc.Callable[[], T], spec: _WorkerSpec) -> T:
    """Run *func* on a daemon worker until it finishes or *spec* expires.

    Returns
    -------
    T
        The value returned by *func*.

    Raises
    ------
    StdinTimeoutError
        If the deadline expires first. The worker is handed to
        :func:`outstanding_workers` when it is still alive.
    """
    outcome: dict[str, object] = {}
    finished = spec.system.create_event()

    def run() -> None:
        """Run *func* on the worker thread and signal completion when done."""
        try:
            _bounded_thread.stash_outcome(outcome, func)()
        finally:
            finished.set()

    worker = spec.system.create_worker(run, name=spec.name)
    worker.start()
    # Deadlines arrive from a validated but arbitrary finite float. Slicing the
    # wait inside ``wait_for_finish`` keeps an over-large one from raising
    # ``OverflowError`` past the shim's bounded diagnostic. The helper also
    # re-reads the clock, so a worker that only becomes observable at or after
    # the deadline is reported as a timeout, exactly as the polled strategy
    # treats readiness at or after the deadline.
    if _bounded_thread.wait_for_finish(finished, spec.deadline, clock=spec.clock):
        return _worker_value(outcome)
    spec.abandon(worker)
    _register_worker(worker)
    raise StdinTimeoutError(spec.timeout, worker_alive=worker.is_alive())


def _worker_spec(capture: _Capture, abandon: _Abandon) -> _WorkerSpec:
    """Build the reader-worker spec shared by every capture strategy.

    Returns
    -------
    _WorkerSpec
        The shared worker configuration, using *abandon* for cancellation.
    """
    return _WorkerSpec(
        name="cmd-mox-stdin-reader",
        timeout=capture.timeout,
        deadline=capture.deadline,
        clock=capture.clock,
        abandon=abandon,
        system=capture.system,
    )


def _do_not_cancel(_worker: threading.Thread) -> None:
    """Leave *worker* blocked; the fallback read cannot be interrupted."""


def _read_fallback(capture: _Capture) -> str:
    """Read *capture* on a tracked daemon worker.

    Returns
    -------
    str
        The stream's text, read through EOF.
    """
    return _await_worker(capture.stream.read, _worker_spec(capture, _do_not_cancel))


def _read_regular_file(capture: _Capture) -> str:
    """Read regular-file stdin on a worker, bounded by the shared deadline.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    plan = typ.cast("_RegularPlan", capture.plan)
    descriptor = plan.descriptor
    decoder = _stdin_decoder(
        capture.stream,
        translate_newlines=capture.system.windows.is_windows,
    )
    # Capture the per-capture read callable, so a worker that outlives the
    # capture cannot observe a different system than the one it planned with.
    read_descriptor = capture.system.read

    def read_all() -> str:
        """Read raw bytes from the descriptor until EOF and return the text."""
        # Raw reads avoid holding TextIOWrapper's buffer lock if this worker
        # outlives the deadline and the interpreter starts shutting down.
        return _decode_until_eof(
            decoder, iter(partial(read_descriptor, descriptor, _READ_CHUNK), b"")
        )

    return _await_worker(read_all, _worker_spec(capture, _do_not_cancel))


def _read_win32(capture: _Capture) -> str:
    """Read a Windows stdin handle, cancelling the read on expiry.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    plan = typ.cast("_Win32Plan", capture.plan)
    handle = plan.handle
    modules = plan.modules
    win32_file = typ.cast("_Win32File", modules[0])
    win32_api = typ.cast("_bounded_thread._Win32Api", modules[1])
    win32_errors = typ.cast("_bounded_thread._PyWinTypes", modules[2])
    request_cancel = partial(
        _bounded_thread.request_synchronous_io_cancel,
        win32file=win32_file,
        win32api=win32_api,
        pywintypes=win32_errors,
    )
    return _await_worker(
        partial(
            _read_win32_until_eof,
            win32_file,
            win32_errors,
            handle,
            _stdin_decoder(
                capture.stream,
                translate_newlines=capture.system.windows.is_windows,
            ),
        ),
        _worker_spec(
            capture,
            partial(
                _abandon_win32_reader,
                request_cancel=request_cancel,
                clock=capture.clock,
            ),
        ),
    )


class _Win32File(_bounded_thread._Win32File, typ.Protocol):
    """``win32file`` surface used by both the reader and the canceller."""

    def ReadFile(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self, handle: object, size: int
    ) -> tuple[int, bytes]:
        """Read up to *size* bytes from *handle*."""


def _read_win32_until_eof(
    win32file: _Win32File,
    pywintypes: _bounded_thread._PyWinTypes,
    handle: object,
    decoder: io.IncrementalNewlineDecoder,
) -> str:
    """Read a Windows stdin *handle* through EOF.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    return _decode_until_eof(
        decoder, iter(partial(_read_win32_chunk, win32file, pywintypes, handle), b"")
    )


def _read_win32_chunk(
    win32file: _Win32File,
    pywintypes: _bounded_thread._PyWinTypes,
    handle: object,
) -> bytes:
    """Read one chunk from a Windows stdin *handle*.

    Returns
    -------
    bytes
        The bytes read, or ``b""`` once the pipe reports EOF.

    Raises
    ------
    OSError
        A ``ReadFile`` failure other than a closed pipe. ``pywintypes.error``
        derives from ``Exception`` rather than ``OSError``, so it is converted
        here: the shim's bounded stdin handler catches ``OSError`` and would
        otherwise let a Windows read failure escape as a traceback. Only the
        numeric code is carried over; the pywin32 message is not surfaced.
    """
    try:
        _status, data = win32file.ReadFile(handle, _READ_CHUNK)
    except pywintypes.error as exc:
        if getattr(exc, "winerror", None) == _ERROR_BROKEN_PIPE:
            return b""
        msg = "stdin handle read failed"
        raise OSError(getattr(exc, "winerror", None), msg) from exc
    return data or b""


def _abandon_win32_reader(
    worker: threading.Thread,
    *,
    request_cancel: cabc.Callable[[threading.Thread], None],
    clock: _MonotonicClock,
) -> None:
    """Cancel a blocked ``ReadFile`` and wait, bounded, for *worker*.

    The capture clock also measures the cancellation grace, so the reader's
    deadline and its unwind policy share one time source.
    """
    _bounded_thread.cancel_and_await_worker(
        worker,
        _do_not_cancel_for_stdin,
        _bounded_thread.CancelPolicy(
            grace=_CANCEL_GRACE,
            request_cancel=request_cancel,
            clock=clock,
        ),
    )


def _do_not_cancel_for_stdin() -> None:
    """Leave stdin open; only the in-flight read is cancelled."""


def _wait_for_readiness(context: _PollContext) -> None:
    """Block until stdin is readable, or raise once the deadline passes.

    Raises
    ------
    StdinTimeoutError
        If the deadline expires before stdin becomes readable.
    """
    while True:
        remaining = context.deadline - context.clock()
        if remaining <= 0:
            raise StdinTimeoutError(context.timeout, worker_alive=False)
        poll_timeout = min(remaining, MAX_POLL_TIMEOUT_MS / 1_000)
        events = context.poller.poll(max(1, math.ceil(poll_timeout * 1_000)))
        if context.clock() >= context.deadline:
            raise StdinTimeoutError(context.timeout, worker_alive=False)
        if events:
            return


def _poll_context(capture: _Capture) -> _PollContext:
    """Build the polled-read context from a complete poll plan.

    Returns
    -------
    _PollContext
        Context for the polled reader.
    """
    plan = typ.cast("_PollPlan", capture.plan)
    descriptor = plan.descriptor
    poller = plan.poller
    return _PollContext(
        descriptor, poller, capture.timeout, capture.deadline, capture.clock
    )


def _read_polled(capture: _Capture) -> str:
    """Read polled stdin through EOF before the shared deadline.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    context = _poll_context(capture)
    read_chunk = getattr(getattr(capture.stream, "buffer", None), "read1", None)
    if not callable(read_chunk):
        return _read_raw_polled(capture, context)
    return _read_buffered(capture, context, read_chunk)


def _read_buffered(
    capture: _Capture,
    context: _PollContext,
    read_chunk: cabc.Callable[[int], bytes | None],
) -> str:
    """Consume buffered stdin without losing text-layer read-ahead.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    return _decode_polled_chunks(
        capture,
        context,
        partial(_read_buffered_chunk, read_chunk),
    )


def _read_buffered_chunk(
    read_chunk: cabc.Callable[[int], bytes | None],
) -> bytes | None:
    """Read a chunk while distinguishing a temporary empty read from EOF.

    Returns
    -------
    bytes or None
        The next chunk, empty bytes at EOF, or ``None`` for no progress.
    """
    try:
        chunk = read_chunk(_POLL_CHUNK)
    except BlockingIOError:
        # read1() may report "some bytes are ready, not enough for a line".
        chunk = None
    return chunk


def _decode_polled_chunks(
    capture: _Capture,
    context: _PollContext,
    next_chunk: cabc.Callable[[], bytes | None],
) -> str:
    """Decode polled chunks until *next_chunk* reports EOF.

    ``None`` means the buffered reader made no progress and the loop should
    wait for readiness again, which is how ``read1`` reports readiness without
    a full line.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    decoder = _stdin_decoder(
        capture.stream,
        translate_newlines=capture.system.windows.is_windows,
    )
    return _decode_until_eof(decoder, _polled_chunks(context, next_chunk))


def _polled_chunks(
    context: _PollContext, next_chunk: cabc.Callable[[], bytes | None]
) -> cabc.Iterator[bytes]:
    """Yield ready chunks, retrying a buffered read that makes no progress."""
    while True:
        _wait_for_readiness(context)
        chunk = next_chunk()
        if chunk is None:
            continue
        if not chunk:
            return
        yield chunk


def _read_raw_polled(capture: _Capture, context: _PollContext) -> str:
    """Read custom stdin descriptors that have no buffered reader.

    Returns
    -------
    str
        The decoded text read through EOF.
    """
    return _decode_polled_chunks(
        capture,
        context,
        partial(capture.system.read, context.descriptor, _POLL_CHUNK),
    )
