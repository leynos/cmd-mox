"""Scripted and deadline-bound tests for bounded stdin capture.

Covers the scripted poller and chunk doubles that make mutant-induced
loops fail fast, the capture plan and poll context fields, readiness
deadlines, and the polled strategy's newline and encoding rules.
"""

from __future__ import annotations

import dataclasses
import os
import types
import typing as typ

import pytest

from cmd_mox import _stdin_capture as capture
from cmd_mox import _stdin_system as stdin_system
from cmd_mox.errors import StdinTimeoutError
from cmd_mox.unittests._shim_test_support import _BufferedInput, _DescriptorStdin
from cmd_mox.unittests._stdin_capture_fakes import (
    _AdvancingPoller,
    _budgeted_poller_system,
    _Clock,
    _DescriptorStream,
    _NoFileno,
    _open_pipe_stream,
    _ScriptedBufferedInput,
    _ScriptedChunks,
    _ScriptedPoller,
    _Stream,
    _SystemDouble,
    _WindowsSystemDouble,
)

if typ.TYPE_CHECKING:
    from cmd_mox._stdin_system import StdinSystem

pytestmark = pytest.mark.usefixtures("no_outstanding_workers")

# --- Scripted polled reads --------------------------------------------------

#: Any non-empty readiness event; the capture only checks truthiness here.
_READY_EVENT = 1
_READY = [(0, _READY_EVENT)]


def _polled_capture(
    stream: object,
    *,
    plan: capture._Plan,
    clock: _Clock,
    system: StdinSystem = stdin_system.SYSTEM_STDIN,
) -> capture._Capture:
    """Build a polled capture over *stream* for a scripted read.

    Returns
    -------
    capture._Capture
        Capture bound to *stream*, *plan*, *clock* and *system*.
    """
    return capture._Capture(
        typ.cast("capture._StdinStream", stream),
        1.0,
        1.0,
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
    poller = _ScriptedPoller(events=[(7, _READY_EVENT)])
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
    poller = _ScriptedPoller()
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        create_poller_override=lambda _descriptor: poller,
    )
    read_fd, write_fd = os.pipe()
    try:
        plan = capture._plan_stdin(_DescriptorStream(read_fd), system=system)
    finally:
        os.close(read_fd)
        os.close(write_fd)

    assert plan.strategy == "poll", "a pipe should be polled"
    assert plan.descriptor == read_fd, "the wrong descriptor was recorded"
    assert plan.poller is poller, "the polled plan lost its poller"
    assert plan.handle is None, "a POSIX plan must not record a Windows handle"


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
def test_plan_for_a_regular_file_records_its_descriptor() -> None:
    """The regular plan records the descriptor and no poller or handle."""
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=False),
        regular_file_override=True,
        create_poller_override=lambda _descriptor: _ScriptedPoller(),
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
    poller = _ScriptedPoller(events=[(3, _READY_EVENT)])

    capture._wait_for_readiness(capture._PollContext(3, poller, 0.25, 1.0, clock))

    assert poller.timeouts == [1_000], (
        "the readiness wait did not use the remaining deadline in milliseconds"
    )


def test_wait_for_readiness_uses_the_remaining_deadline() -> None:
    """The wait is bounded by the deadline remaining at the injected clock."""
    clock = _Clock(now=0.5)
    poller = _ScriptedPoller(events=[(3, _READY_EVENT)])

    capture._wait_for_readiness(capture._PollContext(3, poller, 1.0, 1.0, clock))

    assert poller.timeouts == [500], "the readiness wait ignored the time already spent"


@pytest.mark.parametrize(
    ("poller_kind", "clock_now", "timeout", "expected_waits"),
    [
        pytest.param(
            "no-readiness",
            0.0,
            0.25,
            [1_000],
            id="deadline-reached-without-readiness",
        ),
        pytest.param(
            "ready-at-deadline",
            0.0,
            0.25,
            [1_000],
            id="readiness-reported-at-the-deadline",
        ),
        pytest.param(
            "already-expired",
            1.0,
            0.5,
            [],
            id="deadline-already-reached",
        ),
    ],
)
def test_wait_for_readiness_expires(
    poller_kind: str,
    clock_now: float,
    timeout: float,
    expected_waits: list[int],
) -> None:
    """An expired deadline raises even when readiness is reported."""
    clock = _Clock(now=clock_now)
    poller: _ScriptedPoller | _AdvancingPoller
    if poller_kind == "ready-at-deadline":
        poller = _AdvancingPoller(clock, advance=1.0, events=[(9, _READY_EVENT)])
    elif poller_kind == "no-readiness":
        poller = _AdvancingPoller(clock, advance=1.0)
    else:
        poller = _ScriptedPoller(events=[(9, _READY_EVENT)])

    with pytest.raises(StdinTimeoutError) as excinfo:
        capture._wait_for_readiness(
            capture._PollContext(9, poller, timeout, 1.0, clock)
        )

    assert excinfo.value.timeout == pytest.approx(timeout), (
        "the configured timeout was not recorded"
    )
    assert excinfo.value.worker_alive is False, (
        "a polled timeout cannot leave a reader worker behind"
    )
    assert poller.timeouts == expected_waits, (
        "the expired deadline did not follow its polling contract"
    )


def test_wait_for_readiness_keeps_a_one_millisecond_remainder() -> None:
    """A one-millisecond remainder polls for exactly one tick."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(9, _READY_EVENT)])

    capture._wait_for_readiness(capture._PollContext(9, poller, 1.0, 0.001, clock))

    assert poller.timeouts == [1], (
        "a one-millisecond remainder must not round up to two ticks"
    )


def test_wait_for_readiness_rounds_a_sub_millisecond_remainder_up() -> None:
    """A sub-millisecond remainder still polls for at least one tick."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(9, _READY_EVENT)])

    capture._wait_for_readiness(capture._PollContext(9, poller, 1.0, 0.0004, clock))

    assert poller.timeouts == [1], (
        "a sub-millisecond remainder must round up to one millisecond"
    )


def test_wait_for_readiness_caps_the_poll_timeout() -> None:
    """A long remainder is capped at the largest timeout ``poll`` accepts."""
    clock = _Clock()
    poller = _ScriptedPoller(events=[(9, _READY_EVENT)])

    capture._wait_for_readiness(capture._PollContext(9, poller, 1e9, 1e9, clock))

    assert poller.timeouts == [capture.MAX_POLL_TIMEOUT_MS], (
        "the readiness wait exceeded the poll API's millisecond range"
    )


# --- Polled decoding and strategy reporting ---------------------------------


@pytest.mark.skipif(os.name == "nt", reason="stdin polling is POSIX-specific")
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


@dataclasses.dataclass(frozen=True, slots=True)
class _DecodeCase:
    """One polled-decoding scenario."""

    windows_flag: bool
    payload: bytes
    encoding: str | None
    expected: str


@pytest.mark.parametrize("strategy", ["buffered", "raw"])
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _DecodeCase(
                windows_flag=True,
                payload=b"first\r\nsecond\rthird",
                encoding=None,
                expected="first\nsecond\nthird",
            ),
            id="windows-newlines",
        ),
        pytest.param(
            _DecodeCase(
                windows_flag=False,
                payload="café".encode("latin-1"),
                encoding="latin-1",
                expected="café",
            ),
            id="latin-1-encoding",
        ),
    ],
)
def test_polled_decode_follows_stream_and_platform_settings(
    strategy: str, case: _DecodeCase
) -> None:
    """Polled decoding follows the stream encoding and injected platform."""
    system = _SystemDouble(
        windows=_WindowsSystemDouble(windows_flag=case.windows_flag),
        read_override=_ScriptedChunks([case.payload, b""]),
    )
    plan = capture._Plan(
        "poll", descriptor=0, poller=_ScriptedPoller(events=list(_READY))
    )
    stream: _DescriptorStdin | _DescriptorStream
    if strategy == "buffered":
        stream = _DescriptorStdin(0, buffer=_ScriptedBufferedInput([case.payload, b""]))
    else:
        stream = _DescriptorStream(0)
    if case.encoding is not None:
        stream.encoding = case.encoding

    result = capture._read_polled(
        _polled_capture(stream, plan=plan, clock=_Clock(), system=system)
    )

    assert result == case.expected, "polled decoding ignored a text setting"
