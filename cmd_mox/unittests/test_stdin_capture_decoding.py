r"""Property tests for chunk-boundary decoding in bounded stdin capture.

Each read strategy stores the decoded prefix of every chunk it receives, so a
byte split that lands inside a UTF-8 sequence or between ``\\r`` and ``\\n``
must not change the captured text. These properties drive the strategy loops
with arbitrary byte boundaries rather than with one hand-picked corpus.

The reference text is computed directly from the generated characters, not by
reusing the capture decoder, so a decoder that mistranslates every chunk
cannot hide behind a matching oracle.
"""

from __future__ import annotations

import io
import itertools
import os
import types
import typing as typ

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cmd_mox import _stdin_capture as capture
from cmd_mox._stdin_system import SYSTEM_STDIN, StdinSystem
from cmd_mox.unittests._shim_test_support import (
    _BufferedInput,
    _DescriptorStdin,
)
from cmd_mox.unittests._stdin_capture_fakes import (
    _Clock,
    _DescriptorStream,
    _ScriptedChunks,
    _ScriptedPoller,
    _SystemDouble,
    _WindowsSystemDouble,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = pytest.mark.usefixtures("no_outstanding_workers")

_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="the injected POSIX reader doubles are POSIX-only"
)

# Surrogates cannot be encoded as UTF-8, so they cannot appear in a payload.
_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    max_size=24,
)
# Fractions are mapped onto the payload length, keeping generated cut points
# meaningful for both empty and multi-byte payloads.
_ENCODINGS = st.sampled_from(["utf-8", "utf-16", "latin-1"])
_SPLITS = st.lists(
    st.floats(
        min_value=0.0,
        max_value=1.0,
        allow_nan=False,
        allow_infinity=False,
    ),
    max_size=8,
)


def _split(payload: bytes, fractions: cabc.Iterable[float]) -> list[bytes]:
    """Cut *payload* at the generated boundaries.

    Returns
    -------
    list[bytes]
        Non-empty chunks that concatenate back to *payload*.
    """
    points = sorted({0, len(payload), *(int(f * len(payload)) for f in fractions)})
    return [
        payload[start:stop]
        for start, stop in itertools.pairwise(points)
        if stop > start
    ]


def _expected(payload: bytes, encoding: str, *, translate_newlines: bool) -> str:
    """Read *payload* with the matching text wrapper settings.

    Returns
    -------
    str
        The independent ``TextIOWrapper`` result.
    """
    with io.TextIOWrapper(
        io.BytesIO(payload),
        encoding=encoding,
        newline=None if translate_newlines else "",
    ) as reference:
        return reference.read()


def _scripted(
    chunks: list[bytes], eof: bytes = b""
) -> cabc.Callable[[int, int], bytes]:
    """Return a chunk reader that replays *chunks* and then *eof*.

    Returns
    -------
    cabc.Callable[[int, int], bytes]
        Reader matching the ``(descriptor_or_handle, size)`` call shape.
    """
    replay = iter([*chunks, eof])

    def read(_source: object, _size: int) -> bytes:
        """Return the next scripted chunk.

        Returns
        -------
        bytes
            The next chunk, or the EOF marker once the chunks are exhausted.
        """
        return next(replay)

    return read


def test_shared_decoder_flushes_an_incomplete_sequence_at_eof() -> None:
    """A truncated final character raises instead of silently losing bytes."""
    decoder = capture._stdin_decoder(_DescriptorStream(0), translate_newlines=False)

    with pytest.raises(UnicodeDecodeError):
        capture._decode_until_eof(decoder, [b"complete ", b"\xc3"])


def _capture(
    plan: capture._Plan,
    *,
    stream: capture._StdinStream,
    clock: _Clock,
    system: StdinSystem = SYSTEM_STDIN,
) -> capture._Capture:
    """Build a capture whose deadline is far beyond the fake clock.

    Returns
    -------
    capture._Capture
        Capture bound to *plan*, *stream* and *system* under *clock*.
    """
    return capture._Capture(
        stream=stream,
        timeout=1.0,
        deadline=1.0,
        clock=clock,
        plan=plan,
        system=system,
    )


def _read_regular_bytes(payload: bytes, *, stream: object) -> str:
    """Read *payload* through the regular-file strategy using *stream*.

    Returns
    -------
    str
        The text decoded from the scripted chunks.
    """
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    reader = _ScriptedChunks([payload, b""])
    system = _SystemDouble(read_override=reader)
    try:
        result = capture._read_regular_file(
            _capture(
                capture._RegularPlan(descriptor=read_fd),
                stream=typ.cast("capture._StdinStream", stream),
                clock=_Clock(),
                system=system,
            )
        )
    finally:
        os.close(read_fd)

    assert reader.sources == [read_fd, read_fd], "the wrong descriptor was read"
    assert reader.sizes == [capture._READ_CHUNK] * 2, (
        "the regular reader asked for the wrong chunk size"
    )
    return result


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("settings", "payload", "expected"),
    [
        pytest.param(
            {"encoding": "latin-1", "errors": "strict"},
            b"caf\xe9",
            "café",
            id="non-utf8-encoding",
        ),
        pytest.param(
            {"encoding": "utf-8", "errors": "replace"},
            b"a\xffb",
            "a�b",
            id="non-strict-errors",
        ),
        pytest.param(
            {"encoding": None, "errors": None},
            "café".encode(),
            "café",
            id="none-settings",
        ),
        pytest.param(
            {"encoding": "", "errors": ""},
            "café".encode(),
            "café",
            id="empty-settings",
        ),
        pytest.param({}, "café".encode(), "café", id="missing-settings"),
    ],
)
def test_regular_file_uses_the_stream_text_settings(
    settings: dict[str, object],
    payload: bytes,
    expected: str,
) -> None:
    """The capture decodes with the stream's encoding and error handler."""
    stream = types.SimpleNamespace(**settings)

    assert _read_regular_bytes(payload, stream=stream) == expected, (
        "the capture ignored the stream's text settings"
    )


@_POSIX_ONLY
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"\xff", id="invalid-byte"),
        pytest.param(b"caf\xc3", id="incomplete-multibyte-at-eof"),
    ],
)
def test_regular_file_rejects_strict_invalid_bytes(payload: bytes) -> None:
    """Strict default decoding rejects invalid or truncated input at EOF."""
    stream = types.SimpleNamespace(encoding="utf-8", errors="strict")

    with pytest.raises(UnicodeDecodeError):
        _read_regular_bytes(payload, stream=stream)


@_POSIX_ONLY
def test_regular_file_defaults_to_strict_error_handling() -> None:
    """A stream without text settings uses the strict default handler."""
    with pytest.raises(UnicodeDecodeError):
        _read_regular_bytes(b"\xff", stream=types.SimpleNamespace())


@_POSIX_ONLY
@settings(max_examples=40, deadline=None)
@given(text=_TEXT, splits=_SPLITS, encoding=_ENCODINGS)
def test_regular_file_decode_is_independent_of_chunk_boundaries(
    text: str,
    splits: list[float],
    encoding: str,
) -> None:
    """Regular-file reads decode a payload identically for every byte split."""
    payload = text.encode(encoding, errors="replace")
    chunks = _split(payload, splits)
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    # A per-example system keeps the injected read local to each input; the
    # fixture form is not reset between Hypothesis examples.
    system = _SystemDouble(read_override=_scripted(chunks))
    try:
        result = capture._read_regular_file(
            _capture(
                capture._RegularPlan(descriptor=read_fd),
                stream=_encoded_stream(read_fd, encoding),
                clock=_Clock(),
                system=system,
            )
        )
    finally:
        os.close(read_fd)

    assert result == _expected(payload, encoding, translate_newlines=False), (
        "chunk boundaries changed the decoded text"
    )


def _encoded_stream(descriptor: int, encoding: str) -> _DescriptorStream:
    """Build a descriptor stream with the generated text encoding."""
    stream = _DescriptorStream(descriptor)
    stream.encoding = encoding
    return stream


def _read_raw_polled_pipe(read_fd: int, chunks: list[bytes], encoding: str) -> str:
    """Capture raw polled reads from *read_fd* replaying *chunks*.

    Returns
    -------
    str
        The text decoded by the raw polled strategy.
    """
    poller = _ScriptedPoller(events=[(0, 1)])
    return capture._read_raw_polled(
        _capture(
            capture._PollPlan(descriptor=read_fd, poller=poller),
            stream=_encoded_stream(read_fd, encoding),
            clock=_Clock(),
            system=_SystemDouble(read_override=_scripted(chunks)),
        ),
        capture._PollContext(read_fd, poller, 1.0, 1.0, _Clock()),
    )


def _read_buffered_pipe(read_fd: int, chunks: list[bytes], encoding: str) -> str:
    """Capture buffered polled reads from *read_fd* replaying *chunks*.

    Returns
    -------
    str
        The text decoded by the buffered polled strategy.
    """
    stream = _DescriptorStdin(read_fd, buffer=_BufferedInput([*chunks, b""]))
    stream.encoding = encoding
    return capture._read_polled(
        _capture(
            capture._PollPlan(
                descriptor=read_fd,
                poller=_ScriptedPoller(events=[(0, 1)]),
            ),
            stream=stream,
            clock=_Clock(),
        )
    )


def _assert_decode_independent_of_chunk_boundaries(
    text: str,
    splits: list[float],
    encoding: str,
    read: cabc.Callable[[int, list[bytes], str], str],
) -> None:
    """Assert *read* decodes *text* identically for every generated split."""
    payload = text.encode(encoding, errors="replace")
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    try:
        result = read(read_fd, _split(payload, splits), encoding)
    finally:
        os.close(read_fd)
    assert result == _expected(payload, encoding, translate_newlines=False), (
        "chunk boundaries changed the decoded text"
    )


@_POSIX_ONLY
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(_read_raw_polled_pipe, id="raw-polled"),
        pytest.param(_read_buffered_pipe, id="buffered"),
    ],
)
@settings(max_examples=40, deadline=None)
@given(text=_TEXT, splits=_SPLITS, encoding=_ENCODINGS)
def test_polled_decode_is_independent_of_chunk_boundaries(
    read: cabc.Callable[[int, list[bytes], str], str],
    text: str,
    splits: list[float],
    encoding: str,
) -> None:
    """Polled reads decode a payload identically for every byte split."""
    _assert_decode_independent_of_chunk_boundaries(text, splits, encoding, read)


@settings(max_examples=40, deadline=None)
@given(text=_TEXT, splits=_SPLITS, encoding=_ENCODINGS)
def test_windows_handle_decode_is_independent_of_chunk_boundaries(
    text: str,
    splits: list[float],
    encoding: str,
) -> None:
    """Windows handle reads decode a payload identically for every byte split."""
    payload = text.encode(encoding, errors="replace")
    chunks = _split(payload, splits)
    replay = iter([*chunks, b""])
    win32file = types.SimpleNamespace(ReadFile=lambda _handle, _size: (0, next(replay)))
    stream = _encoded_stream(0, encoding)

    result = capture._read_win32_until_eof(
        typ.cast("capture._Win32File", win32file),
        typ.cast("capture._bounded_thread._PyWinTypes", types.SimpleNamespace()),
        object(),
        capture._stdin_decoder(stream, translate_newlines=os.name == "nt"),
    )

    assert result == _expected(payload, encoding, translate_newlines=os.name == "nt"), (
        "chunk boundaries changed the decoded text"
    )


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
        capture._RegularPlan(descriptor=0),
        system,
    )

    assert capture._read_regular_file(worker_capture) == "first\nsecond\nthird", (
        "regular-file decoding did not apply the Windows newline translation"
    )
