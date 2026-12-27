"""Measure passthrough phases without observing command or stream contents."""

from __future__ import annotations

import contextlib
import time
import typing as typ

from ._correlation import bounded_correlation_id
from .ipc import _observability

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@contextlib.contextmanager
def _passthrough_span(
    phase: typ.Literal["prepare", "execute", "finalize"],
    read_identifier: cabc.Callable[[], str | None],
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
            correlation_id=bounded_correlation_id(read_identifier()),
        )
        # Logging in the shim could contaminate the child's stderr.
        if phase == "execute":
            _observability.record(event)
        else:
            _observability.emit(event)
