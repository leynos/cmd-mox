"""Cross-platform unit tests for the Windows IPC helper module.

``read_pipe_message`` and the pipe-name derivation live in
:mod:`cmd_mox.ipc.windows` and run on any platform once their chunk reader and
error type are supplied, so these tests drive them with scripted stand-ins.
"""

from __future__ import annotations

import pathlib

import pytest

from cmd_mox.ipc import windows
from cmd_mox.ipc.windows import (
    PyWinErrorProtocol,
    derive_pipe_name,
    read_pipe_message,
)

type _FakeReadResponse = tuple[int, bytes] | bytes | str | Exception


def test_derive_pipe_name_is_deterministic(tmp_path: pathlib.Path) -> None:
    """Hashing the same identifier should always return the same pipe name."""
    identifier = pathlib.Path(tmp_path) / "shim" / "ipc.sock"
    first = derive_pipe_name(identifier)
    second = derive_pipe_name(identifier)
    assert first == second


def test_derive_pipe_name_varies_per_identifier(tmp_path: pathlib.Path) -> None:
    """Different identifiers should map to different pipe names."""
    first = derive_pipe_name(pathlib.Path(tmp_path) / "one.sock")
    second = derive_pipe_name(pathlib.Path(tmp_path) / "two.sock")
    assert first != second


def test_derive_pipe_name_uses_expected_prefix(tmp_path: pathlib.Path) -> None:
    """Derived pipe names should start with the platform prefix."""
    pipe = derive_pipe_name(pathlib.Path(tmp_path) / "socket")
    assert pipe.startswith(windows.WINDOWS_PIPE_PREFIX)


def test_windows_error_constants_are_positive() -> None:
    """Windows IPC error constants should be positive integers."""
    assert windows.ERROR_PIPE_BUSY > 0
    assert windows.ERROR_FILE_NOT_FOUND > 0


class _FakeWinError(PyWinErrorProtocol):
    """Stand-in for ``pywintypes.error`` carrying a Windows error code."""

    def __init__(self, winerror: int) -> None:
        """Build the fake error carrying *winerror*."""
        super().__init__(f"fake winerror {winerror}")
        self.winerror = winerror


class _ScriptedReads:
    """Chunk reader that replays scripted responses and records each size."""

    def __init__(self, responses: list[_FakeReadResponse]) -> None:
        """Script the responses that each read replays in order."""
        self._responses = list(responses)
        self.read_sizes: list[int] = []

    def __call__(self, chunk_size: int) -> tuple[int, bytes]:
        """Replay the next scripted response, raising it when it is an error.

        Returns
        -------
        tuple[int, bytes]
            The status and bytes for this chunk.

        Raises
        ------
        AssertionError
            If the script is exhausted, so an over-read fails loudly.
        """
        self.read_sizes.append(chunk_size)
        if not self._responses:
            msg = "No response configured for ReadFile call"
            raise AssertionError(msg)
        response = self._responses.pop(0)
        match response:
            case Exception():
                raise response
            case bytes():
                return (0, response)
            case str():
                return (0, response.encode("utf-8"))
            case _:
                return response


def test_read_pipe_message_collects_chunks_until_complete() -> None:
    """Chunked reads should concatenate data until completion marker."""
    reads = _ScriptedReads([
        (windows.ERROR_MORE_DATA, b"hello "),
        (0, b"world"),
    ])

    payload = read_pipe_message(read_chunk=reads, error=_FakeWinError)

    assert payload == b"hello world", "the chunks were not concatenated in order"
    assert reads.read_sizes == [windows.PIPE_CHUNK_SIZE, windows.PIPE_CHUNK_SIZE], (
        "both reads must request one pipe chunk"
    )


def test_read_pipe_message_returns_partial_on_broken_pipe() -> None:
    """Broken pipes should return any data received before disconnect."""
    reads = _ScriptedReads([
        (windows.ERROR_MORE_DATA, b"partial"),
        _FakeWinError(windows.ERROR_BROKEN_PIPE),
    ])

    payload = read_pipe_message(read_chunk=reads, error=_FakeWinError)

    assert payload == b"partial"


def test_read_pipe_message_raises_unexpected_errors() -> None:
    """Unexpected Windows errors should propagate to callers."""
    reads = _ScriptedReads([_FakeWinError(windows.ERROR_FILE_NOT_FOUND)])

    with pytest.raises(_FakeWinError):
        read_pipe_message(read_chunk=reads, error=_FakeWinError)
