"""One connection vocabulary, asserted across both IPC transports.

The Unix socket server and the Windows named-pipe server report a connection's
fate through :mod:`cmd_mox.ipc._connection_events`. This module drives each
transport without native I/O - the Unix handler through its direct handler
doubles, the named-pipe worker through the scriptable ``pywin32`` fakes - and
asserts that a timeout, a peer close, and a dropped reply produce the *same*
outcome and category on both. A snapshot pins the bounded payload shape so a
future emitter cannot quietly reintroduce a platform-specific label.

Nothing here opens a socket or a pipe: every transport boundary is replaced by
a double that raises the failure the transport would observe.
"""

from __future__ import annotations

import time
import types
import typing as typ

import pytest

from cmd_mox.ipc import _observability, named_pipe
from cmd_mox.ipc import server as unix_server
from cmd_mox.ipc._named_pipe_limits import PipeReadCancelled
from cmd_mox.ipc._server_core import _RequestResult
from cmd_mox.ipc.windows import ERROR_BROKEN_PIPE
from cmd_mox.unittests._named_pipe_fakes import (  # ruff: ignore[unused-import] - re-exported pytest fixtures
    FakeNamedPipeBackend,
    FakeWin32Event,
    FakeWin32File,
    FakeWinError,
    PatchWin32,
    build_state,
    fake_backend_fixture,
    patch_win32_fixture,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from syrupy.assertion import SnapshotAssertion

pytestmark = [pytest.mark.requires_unix_sockets]

#: How each transport reports one connection boundary failure.
type _Boundary = typ.Literal["timeout", "peer_close", "dropped_reply"]

_BOUNDARIES: typ.Final[tuple[_Boundary, ...]] = (
    "timeout",
    "peer_close",
    "dropped_reply",
)

_CONNECTION_OPERATION: typ.Final[str] = "ipc.server.connection"


def _outcome_and_category(
    events: cabc.Sequence[_observability.IPCEvent], transport: str
) -> tuple[str, str]:
    """Return the sole connection event's outcome and category.

    Returns
    -------
    tuple[str, str]
        The ``(outcome, error_category)`` the transport reported.
    """
    [event] = [
        item
        for item in events
        if item.operation == _CONNECTION_OPERATION and item.transport == transport
    ]
    assert event.outcome is not None, "a connection event lost its outcome"
    assert event.error_category is not None, "a connection event lost its category"
    return event.outcome, event.error_category


# ---------------------------------------------------------------------------
# Unix: drive the request handler directly
# ---------------------------------------------------------------------------


def _unix_handler_double(
    read: cabc.Callable[[], bytes],
    *,
    writer: object | None = None,
) -> object:
    """Build the smallest request-handler double for *read* and *writer*.

    Returns
    -------
    object
        A stand-in exposing exactly the attributes the Unix handler reads.
    """
    return types.SimpleNamespace(
        request=types.SimpleNamespace(settimeout=lambda _timeout: None),
        _read_request_payload=read,
        _connection_deadline=time.monotonic() + 1.0,
        _clock=time.monotonic,
        server=types.SimpleNamespace(outer=types.SimpleNamespace(timeout=1.0)),
        wfile=writer,
    )


class _ExpiringWriter:
    """Reply writer whose write outlives the connection budget."""

    def write(self, _payload: bytes) -> int:
        """Fail the write as a spent budget would.

        Raises
        ------
        TimeoutError
            Always, modelling a client that stopped reading the reply.
        """
        raise TimeoutError

    def flush(self) -> None:
        """Never reached, because the write always fails."""


def _unix_connection_outcome(
    monkeypatch: pytest.MonkeyPatch, boundary: _Boundary
) -> tuple[str, str]:
    """Drive the Unix handler through one connection boundary.

    Returns
    -------
    tuple[str, str]
        The ``(outcome, error_category)`` the Unix transport reported.
    """
    if boundary == "timeout":

        def expire() -> bytes:
            """Simulate the request read exceeding the connection budget.

            Raises
            ------
            TimeoutError
                Always, modelling a spent receive budget.
            """
            raise TimeoutError

        handler = _unix_handler_double(expire)
    elif boundary == "peer_close":

        def close() -> bytes:
            """Simulate the peer closing before the request completes.

            Raises
            ------
            ConnectionResetError
                Always, modelling a peer close.
            """
            raise ConnectionResetError

        handler = _unix_handler_double(close)
    else:
        monkeypatch.setattr(
            unix_server,
            "_request_pipeline",
            lambda *_args: types.SimpleNamespace(
                response_bytes=b"reply", correlation_id=None
            ),
        )
        handler = _unix_handler_double(lambda: b"request", writer=_ExpiringWriter())

    with _observability.capture_ipc_events() as events:
        unix_server._IPCHandler.handle(typ.cast("unix_server._IPCHandler", handler))
    return _outcome_and_category(events, "unix")


# ---------------------------------------------------------------------------
# Named pipe: drive the worker through the scriptable fakes
# ---------------------------------------------------------------------------


def _named_pipe_connection_outcome(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    boundary: _Boundary,
) -> tuple[str, str]:
    """Drive the named-pipe worker through one connection boundary.

    Returns
    -------
    tuple[str, str]
        The ``(outcome, error_category)`` the named-pipe transport reported.
    """
    if boundary == "timeout":
        patch_win32()
        state = build_state()

        def cancel(_handle: object, _deadline: float) -> bytes:
            """Simulate a read cancelled by the deadline.

            Raises
            ------
            PipeReadCancelled
                Always, reporting a timeout.
            """
            raise PipeReadCancelled(timed_out=True)

        monkeypatch.setattr(state, "_read_request", cancel)
    elif boundary == "peer_close":
        patch_win32()
        state = build_state()

        def close(_handle: object, _deadline: float) -> bytes:
            """Simulate the client closing the pipe before the request.

            Raises
            ------
            FakeWinError
                Always, carrying ``ERROR_BROKEN_PIPE``.
            """
            raise FakeWinError(ERROR_BROKEN_PIPE)

        monkeypatch.setattr(state, "_read_request", close)
    else:
        patch_win32()
        state = build_state()
        monkeypatch.setattr(state, "_read_request", lambda _handle, _deadline: b"raw")
        monkeypatch.setattr(
            named_pipe.serving,
            "_request_pipeline",
            lambda *_args: _RequestResult(response_bytes=b"reply", correlation_id=None),
        )

        def expire_delivery(*_args: object) -> bool:
            """Report a reply that outlived the connection budget.

            Raises
            ------
            TimeoutError
                Always, at the reply-delivery boundary.
            """
            raise TimeoutError

        monkeypatch.setattr(state, "_deliver_reply", expire_delivery)

    with _observability.capture_ipc_events() as events:
        state._serve_one_request(object(), time.perf_counter())
    return _outcome_and_category(events, "named_pipe")


# ---------------------------------------------------------------------------
# The equivalence contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("boundary", _BOUNDARIES)
def test_both_transports_report_one_connection_vocabulary(
    patch_win32: PatchWin32,
    monkeypatch: pytest.MonkeyPatch,
    boundary: _Boundary,
) -> None:
    """A timeout, a peer close, and a dropped reply mean the same on both."""
    unix = _unix_connection_outcome(monkeypatch, boundary)
    named = _named_pipe_connection_outcome(patch_win32, monkeypatch, boundary)

    assert unix == named, f"the transports disagree on {boundary}: {unix} != {named}"
    # Non-vacuity: a real report, not an empty tuple both sides made the same.
    assert unix[0], "the connection outcome is empty"
    assert unix[1], "the connection category is empty"


def test_the_shared_vocabulary_matches_its_snapshot(
    snapshot: SnapshotAssertion,
) -> None:
    """Pin the bounded outcomes and categories both transports may report."""
    vocabulary = {
        "outcomes": sorted(typ.get_args(_observability.ConnectionOutcome.__value__)),
        "categories": sorted(
            typ.get_args(_observability.ConnectionErrorCategory.__value__)
        ),
        "counter_categories": sorted(_observability._COUNTER_ERROR_CATEGORIES),
    }

    assert vocabulary == snapshot, "the shared connection vocabulary changed"


def test_connection_categories_are_retained_in_counter_keys() -> None:
    """Each shared connection category keeps its own counter dimension."""
    _observability.reset_counters()
    categories = typ.get_args(_observability.ConnectionErrorCategory.__value__)
    try:
        for category in categories:
            _observability.emit(
                _observability.IPCEvent(
                    operation=_CONNECTION_OPERATION,
                    transport="unix",
                    outcome="receive_timeout",
                    error_category=category,
                )
            )

        keyed = {key.error_category for key in _observability.counter_snapshot()}
        assert keyed == set(categories), (
            "a connection category was dropped from the counter key"
        )
    finally:
        _observability.reset_counters()
