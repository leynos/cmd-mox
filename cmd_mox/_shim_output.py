"""Forward shim response streams and preserve controlled exit status."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import time
import typing as typ

from cmd_mox._shim_failures import (
    ResponseFailure,
    ShimEventContext,
    emit_shim_failure,
    exit_ipc_error,
)

if typ.TYPE_CHECKING:
    from cmd_mox.ipc import Response

_SHIM_RESPONSE_STREAM_OPERATION = "ipc.shim.response_stream"


def _write_response(response: Response, *, correlation_id: str | None = None) -> None:
    """Write response streams and exit with the server status."""
    write_failures = [
        failure
        for stream_name, text in (
            ("stdout", response.stdout),
            ("stderr", response.stderr),
        )
        if (
            failure := _write_response_stream(
                stream_name, text, correlation_id=correlation_id
            )
        )
        is not None
    ]
    if write_failures:
        operation, exc = write_failures[0]
        exit_ipc_error(
            exc,
            exit_code=response.exit_code or 1,
            operation=operation,
        )
    sys.exit(response.exit_code)


def _write_response_stream(
    stream_name: typ.Literal["stdout", "stderr"],
    text: str,
    *,
    correlation_id: str | None = None,
) -> ResponseFailure | None:
    """Write one response stream and return its failure, if any."""
    stream = getattr(sys, stream_name)
    started = time.perf_counter()

    def record_failure(
        outcome: typ.Literal["write_failed", "flush_failed"],
        failure_started: float,
        exc: Exception,
    ) -> ResponseFailure:
        """Emit bounded failure metadata and replace the failed stream.

        Returns
        -------
        ResponseFailure
            The failure operation and original exception.
        """
        failure_operation: typ.Literal["response_write", "response_flush"]
        if outcome == "write_failed":
            failure_operation = "response_write"
        else:
            failure_operation = "response_flush"
        emit_shim_failure(
            ShimEventContext(
                _SHIM_RESPONSE_STREAM_OPERATION,
                outcome,
                failure_started,
                correlation_id,
            ),
            exc,
        )
        _replace_failed_stream_with_sink(stream_name, stream)
        return failure_operation, exc

    try:
        stream.write(text)
    except (OSError, ValueError) as exc:
        return record_failure("write_failed", started, exc)
    started = time.perf_counter()
    try:
        stream.flush()
    except (OSError, ValueError) as exc:
        return record_failure("flush_failed", started, exc)
    return None


def _replace_failed_stream_with_sink(
    stream_name: typ.Literal["stdout", "stderr"], failed_stream: object
) -> None:
    """Prevent interpreter shutdown from retrying a failed stream flush."""
    original_name = f"__{stream_name}__"
    original_stream = getattr(sys, original_name, None)
    sink = io.StringIO()
    if failed_stream is original_stream:
        descriptor = 1 if stream_name == "stdout" else 2
        _redirect_descriptor_to_null(descriptor)
        setattr(sys, original_name, sink)
    setattr(sys, stream_name, sink)


def _redirect_descriptor_to_null(descriptor: int) -> None:
    """Best-effort redirect of one descriptor to the null device."""
    with contextlib.suppress(OSError):
        sink_descriptor = os.open(os.devnull, os.O_WRONLY)
        if sink_descriptor != descriptor:
            try:
                os.dup2(sink_descriptor, descriptor)
            finally:
                os.close(sink_descriptor)


def _exit_without_joining_workers(status: int) -> typ.NoReturn:
    """Flush the response streams, then leave without waiting for workers."""
    for stream in (sys.stdout, sys.stderr):
        # A closed or broken stream must not change the status being reported.
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    os._exit(status)
