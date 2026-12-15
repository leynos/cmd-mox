"""Synchronous reply-completion tests for the named-pipe transport.

A synchronous overlapped write and probe read complete inside the issuing
call, so the deadline must still be honoured: a completion that lands at or
after expiry is a timeout, and a budget spent while preparing the write stops
it before any I/O is issued. These cases share one backend double whose
completion moments are scripted against a fake clock, which is why they live
apart from the scripted-fake reply-delivery tests.
"""

from __future__ import annotations

import dataclasses as dc
import time
import typing as typ

import pytest

from cmd_mox.ipc import _named_pipe_reply, named_pipe
from cmd_mox.ipc.windows import ERROR_NO_DATA
from cmd_mox.unittests._named_pipe_fakes import FakeWin32Event, FakeWinError
from cmd_mox.unittests.test_ipc_deadline import _FakeClock


@dc.dataclass(frozen=True, slots=True)
class _ReplyTiming:
    """Scripted completion moments, in seconds after the connection starts."""

    write: float
    read: float
    setup: float | None = None


class _SynchronousReplyBackend:
    """Backend whose write and probe read complete synchronously."""

    WAIT_OBJECT_0 = FakeWin32Event.WAIT_OBJECT_0
    WAIT_TIMEOUT = FakeWin32Event.WAIT_TIMEOUT
    error = FakeWinError

    def __init__(self, clock: _FakeClock, started: float, timing: _ReplyTiming) -> None:
        """Keep the clock and the scripted completion moments."""
        self._clock = clock
        self._started = started
        self._timing = timing
        self.writes = 0

    def create_overlapped(self) -> tuple[object, object]:
        """Return an overlapped structure, optionally spending the budget."""
        if self._timing.setup is not None:
            self._clock.now = self._started + self._timing.setup
        return object(), object()

    def write_file(
        self, handle: object, payload: bytes, overlapped: object
    ) -> tuple[int, object]:
        """Complete the write synchronously at its scripted moment."""
        del handle, payload
        self.writes += 1
        self._clock.now = self._started + self._timing.write
        return 0, overlapped

    def read_file(
        self, handle: object, buffer: object, overlapped: object
    ) -> tuple[int, object]:
        """Report the peer closed, at the probe read's scripted moment."""
        del handle, buffer, overlapped
        self._clock.now = self._started + self._timing.read
        raise FakeWinError(ERROR_NO_DATA)

    def get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Report the bytes the completed write transferred."""
        del handle, overlapped
        return 1

    def close_handle(self, handle: object) -> None:
        """Discard the event handle."""

    def allocate_read_buffer(self, size: int) -> bytearray:
        """Return the probe buffer."""
        return bytearray(size)


@pytest.mark.parametrize(
    ("write_offset", "read_offset", "confirmed"),
    [
        pytest.param(4.5, 4.6, True, id="before-expiry"),
        pytest.param(5.0, 5.0, False, id="at-expiry"),
        pytest.param(5.5, 5.6, False, id="after-expiry"),
        pytest.param(1.0, 5.5, False, id="late-peer-close"),
    ],
)
def test_synchronous_reply_needs_budget_for_completion_and_confirmation(
    write_offset: float,
    read_offset: float,
    *,
    confirmed: bool,
) -> None:
    """A synchronous write or peer close past the deadline is a timeout."""
    started = time.monotonic()
    clock = _FakeClock(started)
    backend = _SynchronousReplyBackend(
        clock, started, _ReplyTiming(write_offset, read_offset)
    )
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        wait=lambda *_args: pytest.fail("a synchronous operation must not wait"),
        cancel=lambda *_args: None,
        clock=clock,
    )

    if confirmed:
        assert delivery.deliver(object(), b"reply", started + 5.0) is True, (
            "an in-budget synchronous reply was not confirmed"
        )
    else:
        with pytest.raises(TimeoutError):
            delivery.deliver(object(), b"reply", started + 5.0)


def test_reply_setup_expiry_refuses_to_issue_the_write() -> None:
    """A budget spent while preparing the write stops it before any I/O."""
    started = time.monotonic()
    clock = _FakeClock(started)
    backend = _SynchronousReplyBackend(
        clock, started, _ReplyTiming(5.6, 5.7, setup=5.5)
    )
    delivery = _named_pipe_reply.ReplyDelivery(
        typ.cast("named_pipe.NamedPipeBackend", backend),
        wait=lambda *_args: pytest.fail("a synchronous operation must not wait"),
        cancel=lambda *_args: None,
        clock=clock,
    )

    with pytest.raises(TimeoutError):
        delivery.deliver(object(), b"reply", started + 5.0)

    assert backend.writes == 0, "the write was issued without budget"
