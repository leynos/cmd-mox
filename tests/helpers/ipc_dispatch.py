"""Shared assertions for bounded IPC dispatch observability tests.

``assert`` statements are confined to ``test_*.py`` modules, so the checks
here raise :class:`AssertionError` explicitly, matching the other helper
modules in this package.
"""

from __future__ import annotations

import math
import typing as typ

from cmd_mox.ipc import _observability, _server_core

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

# Structured-field names that must never appear on an emitted record. The
# stdlib ``LogRecord`` owns ``args``, so command arguments are guarded by the
# value scan in :func:`assert_bounded_fields` instead.
NEVER_LOGGED_KEYS: frozenset[str] = frozenset({
    "command",
    "env",
    "payload",
    "socket_path",
    "stderr",
    "stdin",
    "stdout",
})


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
    if math.isnan(duration) or duration < 0.0:
        msg = "duration_ms must be non-negative"
        raise AssertionError(msg)


def assert_bounded_fields(
    event: dict[str, object], secrets: cabc.Sequence[str]
) -> None:
    """Assert only allowed metadata keys carry payload-free values.

    The dispatch record must never surface command text, arguments, streams, or
    environment data, so each known-secret value is checked against every
    structured field the emitter contributes.

    Raises
    ------
    AssertionError
        If a secret appears in the record or a prohibited field is present.
    """
    allowed = {
        "operation",
        "transport",
        "kind",
        "outcome",
        "duration_ms",
        "invocation_id",
        "correlation_id",
        "error_category",
    }
    emitted = {key: event[key] for key in allowed if key in event}
    rendered = " ".join(str(value) for value in emitted.values())
    rendered += f" {event.get('msg', '')}"
    for secret in secrets:
        if secret in rendered:
            msg = f"{secret!r} leaked into dispatch metadata"
            raise AssertionError(msg)
    banned = NEVER_LOGGED_KEYS & set(event)
    if banned:
        msg = f"payload fields leaked as metadata: {sorted(banned)}"
        raise AssertionError(msg)
