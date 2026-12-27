"""Measure passthrough phases without observing command or stream contents."""

from __future__ import annotations

import contextlib
import time
import typing as typ

from ._correlation import bounded_correlation_id
from .ipc import _observability

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from .domain import Invocation, PassthroughRequest, PassthroughResult


@contextlib.contextmanager
def _passthrough_span(
    phase: typ.Literal["prepare", "execute", "finalize"],
    request: Invocation | PassthroughRequest | PassthroughResult,
) -> cabc.Generator[None]:
    """Read the identifier on exit because preparation may allocate it."""
    started = time.perf_counter()
    outcome = "error"
    try:
        yield
        outcome = "success"
    finally:
        event = _observability.IPCEvent(
            operation=f"passthrough.{phase}",
            duration_ms=_observability.elapsed_ms(started),
            outcome=outcome,
            correlation_id=bounded_correlation_id(request.invocation_id),
        )
        # Logging in the shim could contaminate the child's stderr.
        if phase == "execute":
            _observability.record(event)
        else:
            _observability.emit(event)
