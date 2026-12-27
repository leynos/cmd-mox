"""Unit tests for the Windows IPC client's named-pipe connection retries.

The client now opens and waits through the injected backend, so these tests
build a scripted fake backend rather than replacing module globals. They pin
the retry policy, the bounded decoding errors, and the observability events the
named-pipe transport emits.
"""

from __future__ import annotations

import json
import os
import pathlib
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from cmd_mox.ipc import _observability, client, windows
from cmd_mox.ipc.client import RetryConfig, _ConnectionContext
from cmd_mox.ipc.constants import KIND_INVOCATION
from cmd_mox.ipc.wire import WireFormatError
from cmd_mox.unittests._named_pipe_fakes import (
    FakeWin32File,
    ScriptedRead,
    ScriptedWrite,
)
from tests.helpers.ipc_windows import (
    DummyPipeError,
    build_fake_backend,
    install_backend,
)


def _context(*, attempts: int = 1, timeout: float = 1.0) -> _ConnectionContext:
    """Build a connection context with deterministic retry settings."""
    return _ConnectionContext(
        timeout=timeout,
        retry_config=RetryConfig(attempts=attempts, backoff=0.0, jitter=0.0),
    )


def _scripted_open(outcomes: list[object]) -> cabc.Callable[[], object]:
    """Return a ``CreateFile`` script that raises or returns each outcome."""

    def next_open() -> object:
        """Raise or return the next scripted open result."""
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return next_open


def test_connect_pipe_with_retries_eventually_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure named pipe connections retry when the backend is busy."""
    handle = object()
    file_fake = FakeWin32File(
        create_file_result=_scripted_open([
            DummyPipeError(windows.ERROR_PIPE_BUSY),
            handle,
        ])
    )
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    result = client._connect_pipe_with_retries(
        backend, pathlib.Path("pipe"), _context(attempts=3)
    )

    assert result is handle, "the retried connection did not return its handle"
    assert len(file_fake.create_file_calls) == 2, "the open was not retried"
    assert backend.pipe.wait_calls, "the retry did not wait for availability"


def test_connect_pipe_with_retries_raises_after_non_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-retryable errors bubble up immediately."""
    error = DummyPipeError(windows.ERROR_NO_DATA)
    file_fake = FakeWin32File(create_file_result=_scripted_open([error]))
    backend = build_fake_backend(win32file=file_fake)

    with pytest.raises(DummyPipeError) as excinfo:
        client._connect_pipe_with_retries(backend, "pipe", _context(attempts=2))

    assert excinfo.value is error, "the non-retryable error was replaced"
    assert len(file_fake.create_file_calls) == 1, "a non-retryable error was retried"


def _reply_reads(reply: bytes) -> list[ScriptedRead]:
    """Script *reply* as chunked reads the size-bounded reader will accept.

    A reply longer than one read buffer must arrive through continuation reads
    (``ERROR_MORE_DATA``), exactly as a real pipe delivers it, so the decoder
    sees every byte rather than a single truncated chunk.

    Parameters
    ----------
    reply:
        The reply bytes the server would send.

    Returns
    -------
    list[ScriptedRead]
        One continuation read per full chunk, then a terminal read.
    """
    chunk = windows.PIPE_CHUNK_SIZE
    if len(reply) <= chunk:
        return [ScriptedRead(data=reply, status=0)]
    reads = [
        ScriptedRead(data=reply[offset : offset + chunk], more=True)
        for offset in range(0, len(reply) - chunk, chunk)
    ]
    reads.append(ScriptedRead(data=reply[len(reads) * chunk :], status=0))
    return reads


@pytest.mark.parametrize(
    ("reply", "error_type", "match"),
    [
        pytest.param(
            json.dumps({
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
                "env": {},
                "passthrough": {"invocation_id": "abc"},
            }).encode(),
            WireFormatError,
            "passthrough is missing",
            id="wrong-typed-passthrough",
        ),
        pytest.param(
            b'{"stdout": "", "passthrough": {"invocation_id": "a"}, '
            b'"passthrough": null}',
            RuntimeError,
            "Invalid JSON from IPC server",
            id="duplicate-key",
        ),
        pytest.param(
            b'{"exit_code": ' + b"9" * 5_000 + b"}",
            RuntimeError,
            "Invalid JSON from IPC server",
            id="oversized-integer",
        ),
        pytest.param(
            b"[" * 100_000 + b"]" * 100_000,
            RuntimeError,
            "Invalid JSON from IPC server",
            id="excessive-nesting",
        ),
    ],
)
def test_unexpected_pipe_reply_raises_bounded_client_error(
    monkeypatch: pytest.MonkeyPatch,
    reply: bytes,
    error_type: type[Exception],
    match: str,
) -> None:
    """A named-pipe reply that cannot be decoded surfaces as a bounded error."""
    from cmd_mox.environment import CMOX_IPC_SOCKET_ENV

    handle = object()
    file_fake = FakeWin32File(
        create_file_result=handle,
        writes=[ScriptedWrite()],
        reads=_reply_reads(reply),
    )
    install_backend(monkeypatch, build_fake_backend(win32file=file_fake))
    monkeypatch.setenv(CMOX_IPC_SOCKET_ENV, "pipe")

    with pytest.raises(error_type, match=match):
        client._perform_request(
            b"{}",
            KIND_INVOCATION,
            # The request touches only stand-ins, so a generous budget removes
            # the chance that a slow host consumes it before the read.
            _ConnectionContext(timeout=5.0, retry_config=RetryConfig()),
        )


@pytest.mark.parametrize(
    "winerror",
    [windows.ERROR_PIPE_BUSY, windows.ERROR_FILE_NOT_FOUND],
    ids=["busy", "missing"],
)
def test_connect_pipe_with_retries_retries_busy_and_missing_pipes(
    monkeypatch: pytest.MonkeyPatch, winerror: int
) -> None:
    """Busy and missing pipes are retried with the computed deadline."""
    handle = object()
    error = DummyPipeError(winerror)
    file_fake = FakeWin32File(create_file_result=_scripted_open([error, handle]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    result = client._connect_pipe_with_retries(
        backend,
        "pipe",
        _connection_context(attempts=3, backoff=0.05),
    )

    assert result is handle, "the retried connection did not return its handle"
    assert len(file_fake.create_file_calls) == 2, "the open was not retried"
    assert len(backend.pipe.wait_calls) == 1, "the retry did not wait exactly once"
    name, wait_ms = backend.pipe.wait_calls[0]
    assert name == "pipe", "the wait used another pipe name"
    assert 1 <= wait_ms <= 50, "the wait did not use the computed backoff"


def test_connect_pipe_with_retries_converts_a_path_like_to_its_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``Path`` identifier reaches Win32 as the filesystem string."""
    handle = object()
    file_fake = FakeWin32File(create_file_result=handle)
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)
    pipe_path = pathlib.Path("nested") / "ipc.pipe"

    client._connect_pipe_with_retries(backend, pipe_path, _context())

    [opened_name, *_rest] = file_fake.create_file_calls[0]
    assert opened_name == os.fspath(pipe_path), (
        "the path-like identifier was not converted before opening"
    )


def test_connect_pipe_with_retries_rejects_an_expired_zero_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero deadline is expired rather than treated as absent."""
    file_fake = FakeWin32File(create_file_result=object())
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)
    monkeypatch.setattr(
        client,
        "compute_deadline",
        lambda *_a, **_k: pytest.fail("a zero deadline was replaced"),
    )

    with pytest.raises(TimeoutError):
        client._connect_pipe_with_retries(
            backend,
            "pipe",
            _ConnectionContext(
                timeout=1.0,
                retry_config=RetryConfig(attempts=2, backoff=0.0, jitter=0.0),
                deadline=0.0,
            ),
        )

    assert not file_fake.create_file_calls, "an expired deadline still opened the pipe"


def test_connect_pipe_with_retries_checks_the_budget_before_each_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every retry attempt re-checks the shared budget before opening."""
    handle = object()
    error = DummyPipeError(windows.ERROR_PIPE_BUSY)
    file_fake = FakeWin32File(create_file_result=_scripted_open([error, handle]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)
    checked: list[float] = []

    def remaining(deadline: float) -> float:
        """Allow the first attempt, then report the budget as spent."""
        checked.append(deadline)
        if file_fake.create_file_calls:
            raise TimeoutError("expired")
        return 1.0

    monkeypatch.setattr(client, "remaining", remaining)

    with pytest.raises(TimeoutError):
        client._connect_pipe_with_retries(
            backend,
            "pipe",
            _ConnectionContext(
                timeout=1.0,
                retry_config=RetryConfig(attempts=2, backoff=0.0, jitter=0.0),
                deadline=5.0,
            ),
        )

    assert checked == [5.0, 5.0, 5.0], "the budget was not checked per attempt"
    assert len(file_fake.create_file_calls) == 1, "the retry opened after expiry"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(DummyPipeError(windows.ERROR_NO_DATA), id="non-retryable-code"),
        pytest.param(OSError("unexpected"), id="unrelated-error"),
    ],
)
def test_connect_pipe_with_retries_propagates_non_retryable_errors(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """Non-retryable failures surface immediately and are never waited on."""
    file_fake = FakeWin32File(create_file_result=_scripted_open([error]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    with pytest.raises(type(error)) as excinfo:
        client._connect_pipe_with_retries(
            backend, "pipe", _connection_context(attempts=3, backoff=0.05)
        )

    assert excinfo.value is error, "the non-retryable error was replaced"
    assert len(file_fake.create_file_calls) == 1, "a non-retryable error was retried"
    assert not backend.pipe.wait_calls, "a non-retryable error still waited"


def test_connect_pipe_with_retries_raises_the_last_busy_error_after_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhaustion re-raises the final retryable error verbatim."""
    first = DummyPipeError(windows.ERROR_PIPE_BUSY)
    last = DummyPipeError(windows.ERROR_PIPE_BUSY)
    file_fake = FakeWin32File(create_file_result=_scripted_open([first, last]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    with pytest.raises(DummyPipeError) as excinfo:
        client._connect_pipe_with_retries(backend, "pipe", _context(attempts=2))

    assert excinfo.value is last, "the final pipe error was not propagated"
    assert len(file_fake.create_file_calls) == 2, "the retry count was not respected"
    assert len(backend.pipe.wait_calls) == 1, "a wait ran after the final attempt"


def test_connect_pipe_with_retries_uses_linear_zero_jitter_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-jitter backoff grows linearly by the configured step."""
    busy = DummyPipeError(windows.ERROR_PIPE_BUSY)
    handle = object()
    file_fake = FakeWin32File(create_file_result=_scripted_open([busy, busy, handle]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    client._connect_pipe_with_retries(
        backend, "pipe", _connection_context(attempts=3, backoff=0.05)
    )

    delays = [wait_ms for _name, wait_ms in backend.pipe.wait_calls]
    assert delays == [50, 100], "the backoff was not linear from the configured step"


def test_connect_pipe_with_retries_emits_named_pipe_retry_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every failed named-pipe attempt emits a bounded retry event."""
    busy = DummyPipeError(windows.ERROR_PIPE_BUSY)
    handle = object()
    file_fake = FakeWin32File(create_file_result=_scripted_open([busy, handle]))
    backend = build_fake_backend(win32file=file_fake)
    install_backend(monkeypatch, backend)

    with _observability.capture_ipc_events() as events:
        client._connect_pipe_with_retries(backend, "pipe", _context(attempts=2))

    retries = [
        event for event in events if event.operation == "ipc.client.connect_retry"
    ]
    assert len(retries) == 1, "one retry event was expected"
    assert retries[0].transport == "named_pipe", "the transport was mislabelled"
    assert retries[0].attempt == 1, "retry attempts must be reported 1-based"
    assert retries[0].error_category == "FakeWinError", "the category was lost"


def _connection_context(*, attempts: int, backoff: float) -> _ConnectionContext:
    """Build a context with a non-zero backoff for the linear-growth test."""
    return _ConnectionContext(
        timeout=10.0,
        retry_config=RetryConfig(attempts=attempts, backoff=backoff, jitter=0.0),
    )
