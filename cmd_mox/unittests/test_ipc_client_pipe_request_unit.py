"""Unit tests for the Windows IPC client's pipe request helpers.

These tests run on every platform: the client builds a scripted fake backend
instead of touching native named pipes, so connecting, the overlapped write,
the chunked reply read, per-phase deadlines, deadline cancellation, and the
exactly-once handle close are all exercised without a Windows host.
"""

from __future__ import annotations

import pathlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cmd_mox.ipc import _overlapped_io, client, windows
from cmd_mox.ipc.client import RetryConfig, _ConnectionContext
from cmd_mox.ipc.windows import ERROR_IO_PENDING
from cmd_mox.unittests._named_pipe_fakes import (
    FakeNamedPipeBackend,
    FakeWin32File,
    FakeWinError,
    ScriptedRead,
    ScriptedWrite,
    closed_pipe_handles,
)
from tests.helpers.ipc_windows import (
    DummyPipeError,
    build_fake_backend,
    install_backend,
)

_TIMEOUT_MESSAGE = "IPC client operation timed out"


def _bind_stalled_clock(
    monkeypatch: pytest.MonkeyPatch, backend: FakeNamedPipeBackend
) -> None:
    """Make a stalled wait deterministic against the host clock.

    The client's deadline, the shared helper's session clock, and
    ``remaining_or_none`` all read ``time.monotonic``, so patching that one
    source drives them onto a common timeline. Each wait advances the clock by
    the milliseconds it asked for and reports a timeout, so the deadline is
    spent by successive waits rather than by real elapsed time.
    """
    now = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])

    def stalled_wait(_handles: object, wait_ms: int) -> int:
        """Advance the shared clock by the wait, then report a timeout."""
        now[0] += wait_ms / 1000
        return backend.WAIT_TIMEOUT

    monkeypatch.setattr(backend, "wait", stalled_wait, raising=False)


def _context(
    *, timeout: float = 1.0, attempts: int = 1, deadline: float | None = None
) -> _ConnectionContext:
    """Build a connection context for one pipe request."""
    return _ConnectionContext(
        timeout=timeout,
        retry_config=RetryConfig(attempts=attempts, backoff=0.0, jitter=0.0),
        deadline=deadline,
    )


def test_send_pipe_request_writes_then_reads_and_closes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request is written whole, the reply read, and the handle closed once."""
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=[
            ScriptedRead(data=b"reply", status=0),
            ScriptedRead(error=FakeWinError(windows.ERROR_BROKEN_PIPE)),
        ],
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))

    result = client._send_pipe_request(pathlib.Path("socket"), b"payload", _context())

    assert result == b"reply", "the pipe reply was not returned"
    assert [(h, payload) for h, payload, _ in file_fake.overlapped_writes] == [
        (handle, b"payload")
    ], "the request did not reach the overlapped write whole"
    assert not file_fake.flushes, "the client flushed rather than relying on the read"
    assert closed_pipe_handles(file_fake) == [handle], (
        "the handle was not closed exactly once"
    )


def test_send_pipe_request_reads_a_multi_chunk_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply spanning chunks is concatenated until the terminal status.

    ``ERROR_MORE_DATA`` means the read buffer filled completely, so the
    continuation chunk is exactly one chunk long; only the terminal chunk may
    be shorter. The test therefore sizes the first chunk to the read buffer.
    """
    handle = object()
    first_chunk = b"a" * windows.PIPE_CHUNK_SIZE
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=[
            ScriptedRead(data=first_chunk, more=True),
            ScriptedRead(data=b"second", status=0),
        ],
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))

    result = client._send_pipe_request(pathlib.Path("socket"), b"q", _context())

    assert result == first_chunk + b"second", "the reply chunks were not concatenated"
    assert file_fake.read_calls == 2, "the reader stopped before the final chunk"


def test_send_pipe_request_times_out_and_closes_when_the_read_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled reply read is cancelled at the deadline and the handle closed."""
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=[ScriptedRead(status=ERROR_IO_PENDING)],
    )
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    _bind_stalled_clock(monkeypatch, backend)

    with pytest.raises(TimeoutError) as excinfo:
        client._send_pipe_request(
            pathlib.Path("socket"),
            b"payload",
            _context(timeout=0.05),
        )

    assert str(excinfo.value) == _TIMEOUT_MESSAGE, "the timeout message changed"
    assert file_fake.cancelled == [handle], "the stalled read was not cancelled"
    assert closed_pipe_handles(file_fake) == [handle], (
        "the handle was not closed after the timeout"
    )


def test_send_pipe_request_times_out_when_the_write_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled request write raises TimeoutError, not the internal signal.

    The write phase shares the reply read's translation: a full pipe that never
    drains must surface as the documented ``TimeoutError`` rather than leaking
    ``OverlappedCancelled`` to a caller that only catches timeouts.
    """
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite(status=ERROR_IO_PENDING)],
    )
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    _bind_stalled_clock(monkeypatch, backend)

    with pytest.raises(TimeoutError) as excinfo:
        client._send_pipe_request(
            pathlib.Path("socket"),
            b"a" * (windows.PIPE_CHUNK_SIZE + 1),
            _context(timeout=0.05),
        )

    assert str(excinfo.value) == _TIMEOUT_MESSAGE, "the timeout message changed"
    assert closed_pipe_handles(file_fake) == [handle], (
        "the handle was not closed after the write timed out"
    )


def test_send_pipe_request_reuses_the_context_deadline_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supplied future deadline is honoured and used by both I/O phases."""
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=[ScriptedRead(data=b"reply", status=0)],
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))
    monkeypatch.setattr(
        client,
        "compute_deadline",
        lambda *_a, **_k: pytest.fail("a supplied deadline was recomputed"),
    )
    # Record the deadline each phase is bounded by, so a phase that substitutes
    # a fresh one-second budget for the supplied 200.0 is caught.
    phase_deadlines: dict[str, float] = {}
    real_write = client.write_overlapped_message
    real_read = client.read_overlapped_chunk

    def spy_write(
        session: _overlapped_io.PipeIoSession,
        h: object,
        payload: bytes,
        *,
        deadline: float,
    ) -> None:
        """Record the write phase's deadline, then perform the real write."""
        phase_deadlines["write"] = deadline
        real_write(session, h, payload, deadline=deadline)

    def spy_read(
        session: _overlapped_io.PipeIoSession,
        h: object,
        *,
        chunk_size: int,
        deadline: float,
    ) -> tuple[int, bytes]:
        """Record the read phase's deadline, then perform the real read."""
        phase_deadlines["read"] = deadline
        return real_read(session, h, chunk_size=chunk_size, deadline=deadline)

    monkeypatch.setattr(client, "write_overlapped_message", spy_write)
    monkeypatch.setattr(client, "read_overlapped_chunk", spy_read)
    monkeypatch.setattr(client.time, "monotonic", lambda: 100.0)

    result = client._send_pipe_request(
        pathlib.Path("socket"), b"payload", _context(deadline=200.0)
    )

    assert result == b"reply", "the supplied deadline was replaced"
    assert phase_deadlines == {"write": 200.0, "read": 200.0}, (
        "a phase did not receive the supplied deadline"
    )
    assert closed_pipe_handles(file_fake) == [handle], (
        "the handle was not closed exactly once"
    )


def test_send_pipe_request_treats_a_zero_deadline_as_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero deadline is a spent budget, not an absent one."""
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=[ScriptedRead(data=b"reply", status=0)],
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))
    monkeypatch.setattr(
        client,
        "compute_deadline",
        lambda *_a, **_k: pytest.fail("a zero deadline was replaced"),
    )

    with pytest.raises(TimeoutError):
        client._send_pipe_request(
            pathlib.Path("socket"), b"payload", _context(deadline=0.0)
        )

    assert file_fake.read_calls == 0, "an expired deadline still read a reply"


def test_send_pipe_request_closes_the_handle_when_the_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing write skips the read and still closes the handle once."""
    handle = object()
    failure = FakeWinError(windows.ERROR_PIPE_BUSY)
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite(start_error=failure)],
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))

    with pytest.raises(FakeWinError) as excinfo:
        client._send_pipe_request(pathlib.Path("socket"), b"payload", _context())

    assert excinfo.value is failure, "the write error was replaced"
    assert file_fake.read_calls == 0, "the read ran after the write failed"
    assert closed_pipe_handles(file_fake) == [handle], (
        "the handle was not closed exactly once"
    )


def test_send_pipe_request_retries_a_busy_pipe_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy first open is retried and the eventual handle used."""
    handle = object()
    busy = DummyPipeError(windows.ERROR_PIPE_BUSY)
    outcomes = [busy, handle]

    def next_open() -> object:
        """Raise the busy error once, then return the eventual handle."""
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    file_fake = FakeWin32File(
        create_file_result=next_open,
        writes=[ScriptedWrite()],
        reads=[ScriptedRead(data=b"ok", status=0)],
    )
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    result = client._send_pipe_request(
        pathlib.Path("socket"), b"payload", _context(attempts=2)
    )

    assert result == b"ok", "the retried request did not return its reply"
    assert len(file_fake.create_file_calls) == 2, "the connect was not retried"
    assert backend.pipe.wait_calls, "the retry did not wait for availability"
    assert closed_pipe_handles(file_fake) == [handle], (
        "the eventual handle was not closed"
    )


@pytest.mark.parametrize(
    ("winerror", "attempt", "max_retries", "expected"),
    [
        pytest.param(windows.ERROR_PIPE_BUSY, 0, 3, True, id="busy-first"),
        pytest.param(windows.ERROR_FILE_NOT_FOUND, 1, 3, True, id="missing-second"),
        pytest.param(windows.ERROR_PIPE_BUSY, 2, 3, False, id="busy-last"),
        pytest.param(windows.ERROR_PIPE_BUSY, 0, 1, False, id="single-attempt"),
        pytest.param(windows.ERROR_NO_DATA, 0, 3, False, id="non-retryable-code"),
        pytest.param(None, 0, 3, False, id="missing-winerror"),
    ],
)
def test_should_retry_pipe_error_checks_code_and_remaining_attempts(
    winerror: int | None, attempt: int, max_retries: int, *, expected: bool
) -> None:
    """Only busy or missing pipes with attempts remaining are retried."""
    exc = type("Exc", (), {"winerror": winerror})()

    assert client._should_retry_pipe_error(exc, attempt, max_retries) is expected, (
        "the retry decision was wrong"
    )


@given(
    winerror=st.sampled_from([
        windows.ERROR_PIPE_BUSY,
        windows.ERROR_FILE_NOT_FOUND,
        windows.ERROR_NO_DATA,
        0,
        None,
    ]),
    attempt=st.integers(min_value=0, max_value=10),
    max_retries=st.integers(min_value=0, max_value=10),
)
def test_should_retry_pipe_error_matches_the_documented_rule(
    winerror: int | None, attempt: int, max_retries: int
) -> None:
    """Retrying happens exactly for a retryable code with attempts remaining."""
    retryable = winerror in {windows.ERROR_PIPE_BUSY, windows.ERROR_FILE_NOT_FOUND}
    expected = retryable and attempt < max_retries - 1
    exc = type("Exc", (), {"winerror": winerror})()

    decision = client._should_retry_pipe_error(exc, attempt, max_retries)

    assert decision is expected, "the retry decision diverged from the rule"


def test_should_retry_pipe_error_rejects_errors_without_a_winerror() -> None:
    """An error carrying no Windows code is never retried."""
    assert client._should_retry_pipe_error(object(), 0, 3) is False, (
        "an error without a winerror was retried"
    )
