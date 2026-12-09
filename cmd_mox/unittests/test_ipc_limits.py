"""Tests for the transport-neutral IPC limits and size error."""

from __future__ import annotations

import threading

from hypothesis import given
from hypothesis import strategies as st

from cmd_mox.ipc import windows
from cmd_mox.ipc._limits import (
    MAX_ACTIVE_CLIENTS,
    MAX_MESSAGE_SIZE,
    ClientSlot,
    acquire_client_slot,
)
from cmd_mox.ipc._limits import MessageTooLargeError as SharedSizeError
from cmd_mox.ipc.windows import PipeMessageTooLargeError


def test_shared_limits_name_the_agreed_bounds() -> None:
    """Both transports share one 8 MiB message cap and one 64-client cap."""
    assert MAX_MESSAGE_SIZE == 8 * 1024 * 1024, "the message cap changed"
    assert MAX_ACTIVE_CLIENTS == 64, "the active-client cap changed"
    assert windows.MAX_MESSAGE_SIZE is MAX_MESSAGE_SIZE, "windows did not re-export"


def test_shared_size_error_carries_only_byte_counts() -> None:
    """The shared error reports counts and never the payload."""
    error = SharedSizeError(received=12, limit=8)

    assert error.received == 12, "the received count was not stored"
    assert error.limit == 8, "the limit was not stored"
    assert str(error) == "message exceeded the 8-byte limit", "message changed"
    assert vars(error) == {"received": 12, "limit": 8}, "unexpected error fields"


def test_pipe_size_error_keeps_its_established_contract() -> None:
    """The named-pipe spelling stays a subclass with its original message."""
    error = PipeMessageTooLargeError(received=12, limit=8)

    assert isinstance(error, SharedSizeError), "the pipe error is not a subclass"
    assert error.args == ("named pipe message exceeded the 8-byte limit",), (
        "the pipe error message or args changed"
    )
    assert vars(error) == {"received": 12, "limit": 8}, "unexpected error fields"


def test_acquire_client_slot_reserves_one_permit() -> None:
    """A successful acquisition holds exactly one permit until release."""
    semaphore = threading.BoundedSemaphore(1)

    slot = acquire_client_slot(semaphore)

    assert slot is not None, "the free permit was not acquired"
    assert semaphore.acquire(blocking=False) is False, "the permit was not held"
    slot.release()
    assert semaphore.acquire(blocking=False) is True, "the permit was not returned"
    # Return the probe's permit so the double is left fully available.
    semaphore.release()


def test_acquire_client_slot_returns_none_at_capacity() -> None:
    """An exhausted semaphore refuses the acquisition without blocking."""
    semaphore = threading.BoundedSemaphore(1)
    slot = acquire_client_slot(semaphore)
    assert slot is not None, "the first permit was not acquired"

    assert acquire_client_slot(semaphore) is None, "an exhausted permit was acquired"

    slot.release()


def test_client_slot_release_returns_the_permit_exactly_once() -> None:
    """Repeated release calls return the permit once, not once per call."""
    semaphore = threading.BoundedSemaphore(1)
    slot = acquire_client_slot(semaphore)
    assert slot is not None, "the permit was not acquired"

    slot.release()
    slot.release()

    assert semaphore.acquire(blocking=False) is True, "the permit was not returned"
    assert semaphore.acquire(blocking=False) is False, "the permit was returned twice"
    semaphore.release()


def test_client_slot_released_property_tracks_the_latch() -> None:
    """The ``released`` view turns true only after ``release``."""
    semaphore = threading.BoundedSemaphore(1)
    slot = acquire_client_slot(semaphore)
    assert slot is not None, "the permit was not acquired"

    assert slot.released is False, "a held permit reported released"

    slot.release()

    assert slot.released is True, "a returned permit still reported held"


_ACQUIRE = 0
_RELEASE = 1
_RELEASE_AGAIN = 2


def _outstanding(held: list[ClientSlot]) -> int:
    """Count the slots whose permit has not been returned."""
    return sum(1 for slot in held if not slot.released)


def _acquire_within_bound(
    semaphore: threading.BoundedSemaphore,
    held: list[ClientSlot],
    bound: int,
) -> None:
    """Acquire one slot, asserting the semaphore honours its bound."""
    outstanding = _outstanding(held)
    slot = acquire_client_slot(semaphore)
    if outstanding == bound:
        assert slot is None, "an exhausted semaphore admitted a client"
    else:
        assert slot is not None, "a free permit was refused"
        held.append(slot)


def _release_arbitrary_slot(
    held: list[ClientSlot],
    index: int,
    operation: int,
) -> None:
    """Release an arbitrary slot, including one already released."""
    if held:
        held[(index + operation) % len(held)].release()


def _assert_all_permits_recovered(
    semaphore: threading.BoundedSemaphore,
    bound: int,
) -> None:
    """Assert every permit came back exactly once."""
    for _ in range(bound):
        assert semaphore.acquire(blocking=False) is True, "a permit was lost"
    assert semaphore.acquire(blocking=False) is False, "a permit was duplicated"


@given(
    operations=st.lists(
        st.integers(min_value=_ACQUIRE, max_value=_RELEASE_AGAIN),
        max_size=20,
    ),
)
def test_client_slots_never_exceed_the_semaphore_bound(
    operations: list[int],
) -> None:
    """Acquiring and repeatedly releasing never overfills the semaphore."""
    bound = 2
    semaphore = threading.BoundedSemaphore(bound)
    held: list[ClientSlot] = []

    for index, operation in enumerate(operations):
        if operation == _ACQUIRE:
            _acquire_within_bound(semaphore, held, bound)
        else:
            _release_arbitrary_slot(held, index, operation)
        assert _outstanding(held) <= bound, "the semaphore bound was exceeded"

    for slot in held:
        slot.release()
    _assert_all_permits_recovered(semaphore, bound)
