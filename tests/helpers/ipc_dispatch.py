"""Shared assertions for bounded IPC dispatch observability tests.

``assert`` statements are confined to ``test_*.py`` modules, so the checks
here raise :class:`AssertionError` explicitly, matching the other helper
modules in this package.
"""

from __future__ import annotations

import typing as typ

from cmd_mox.ipc import _observability, _server_core

if typ.TYPE_CHECKING:
    import pytest


def dispatch_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    """Return bounded IPC dispatch records captured by *caplog*.

    Returns
    -------
    list[dict[str, object]]
        Dispatch outcome records emitted by the shared pipeline.
    """
    return [
        record.__dict__
        for record in caplog.records
        if record.__dict__.get("operation") == _server_core.DISPATCH_OPERATION
    ]


def assert_single_counter_increment(
    emitted: list[_observability.IPCEvent],
    counters_before: dict[_observability.EventKey, int],
) -> None:
    """Assert the captured event increments its bounded counter once."""
    [event] = emitted
    event_key = event.key()
    counters_after = _observability.counter_snapshot()
    if counters_after.get(event_key, 0) != counters_before.get(event_key, 0) + 1:
        msg = "Dispatch event must increment its counter exactly once"
        raise AssertionError(msg)


def assert_bounded_duration(event: dict[str, object]) -> None:
    """Assert the dispatch record carries a plausible scoped duration."""
    duration = event.get("duration_ms")
    if not isinstance(duration, float):
        msg = "duration_ms must be a float"
        raise TypeError(msg)
    if duration < 0.0:
        msg = "duration_ms must be non-negative"
        raise AssertionError(msg)
