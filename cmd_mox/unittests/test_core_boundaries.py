"""Boundary values shared by retries, workers and request handling."""

from __future__ import annotations

import math
from unittest import mock

import pytest

from cmd_mox import (
    CmdMox,
    Invocation,
    Response,
    _correlation,
    response_strategy,
)
from cmd_mox import _argument_redaction as redaction
from cmd_mox import _bounded_thread as workers
from cmd_mox import _validators as validators


def test_correlation_length_limit() -> None:
    """Keep the last valid byte and reject longer or malformed identifiers."""
    limit = "a" * _correlation.MAX_CORRELATION_ID_LENGTH
    assert _correlation.bounded_correlation_id(limit) == limit, "Lost valid identifier"
    for invalid in (None, 1, "", limit + "a", "x\ny"):
        assert _correlation.bounded_correlation_id(invalid) is None, (
            "Invalid identifier accepted"
        )


def test_retry_boundaries() -> None:
    """Allow zero backoff, exactly one attempt, and both jitter endpoints."""
    validators.validate_retry_attempts(1)
    validators.validate_retry_backoff(0.0)
    validators.validate_retry_jitter(0.0)
    validators.validate_retry_jitter(1.0)
    validators.validate_optional_timeout(None, name="budget")
    with pytest.raises(ValueError, match=r"^attempts must be >= 1$"):
        validators.validate_retry_attempts(0)
    with pytest.raises(TypeError, match=r"^attempts must be an integer$"):
        validators.validate_retry_attempts(attempts=True)
    with pytest.raises(TypeError, match=r"^backoff must be a real number$"):
        validators.validate_retry_backoff(backoff=False)
    with pytest.raises(TypeError, match=r"^jitter must be a real number$"):
        validators.validate_retry_jitter(jitter=True)
    with pytest.raises(TypeError, match=r"^budget must be a real number$") as failure:
        validators.validate_optional_timeout(timeout=False, name="budget")
    assert isinstance(failure.value.__cause__, TypeError), "Lost timeout cause"


@pytest.mark.parametrize("value", [-0.01, math.inf, math.nan])
def test_non_finite_retry_values(value: float) -> None:
    """Reject invalid retry settings with the relevant option name."""
    with pytest.raises(ValueError, match=r"^backoff must be >= 0 and finite$"):
        validators.validate_retry_backoff(value)
    with pytest.raises(
        ValueError, match=r"^jitter must be between 0 and 1 and finite$"
    ):
        validators.validate_retry_jitter(value)
    with pytest.raises(ValueError, match=r"^budget must be > 0 and finite$") as failure:
        validators.validate_optional_timeout(value, name="budget")
    assert isinstance(failure.value.__cause__, ValueError), "Lost invalid timeout cause"


def test_worker_outcomes() -> None:
    """Keep the exact result or exception for the waiting thread."""
    outcome: dict[str, object] = {}
    workers.stash_outcome(outcome, lambda: 42)()
    assert outcome == {"value": 42}, "Worker result lost"
    outcome.clear()
    failure = KeyboardInterrupt()
    workers.stash_outcome(outcome, mock.Mock(side_effect=failure))()
    assert outcome == {"error": failure}, "Worker interruption lost"


@pytest.mark.parametrize("failure", [None, OSError("cancel")])
def test_cancel_releases_native_handle(failure: OSError | None) -> None:
    """Close the native handle once even when cancellation fails."""
    api, file = mock.Mock(), mock.Mock()
    file.CancelSynchronousIo.side_effect = failure
    thread = mock.Mock(native_id=153)
    workers.request_synchronous_io_cancel(
        thread, win32file=file, win32api=api, pywintypes=None
    )
    assert api.OpenThread.call_args.args == (1, False, 153), "Wrong native access"
    file.CancelSynchronousIo.assert_called_once_with(api.OpenThread.return_value)
    file.CloseHandle.assert_called_once_with(api.OpenThread.return_value)


def test_handle_close_is_idempotent() -> None:
    """Suppress only the selected close failure and never retry it."""
    file = mock.Mock()
    file.CloseHandle.side_effect = OSError("closed")
    closer = workers.HandleCloser(42, win32file=file, suppress=(OSError,))
    closer.close()
    closer.close()
    file.CloseHandle.assert_called_once_with(42)
    with pytest.raises(OSError, match="closed"):
        workers.HandleCloser(42, win32file=file).close()


def test_response_environment_ownership() -> None:
    """Static responses are copied, dynamic handlers receive the live invocation."""
    invocation = Invocation(command="echo", args=[], stdin="", env={})
    assert response_strategy.default_response(invocation).stdout == "echo", (
        "Missing echo"
    )
    double = CmdMox().stub("echo").returns(stdout="static")
    double.response.env["key"] = "original"
    result = response_strategy.execute_handler(double, invocation)
    response_strategy.finalize_response_env(result, {"key": "ignored", "new": "value"})
    assert result.env == {"key": "original", "new": "value"}, "Wrong merge priority"
    assert double.response.env == {"key": "original"}, "Static environment mutated"
    handler = mock.Mock(return_value=Response(stdout="dynamic"))
    dynamic = CmdMox().stub("another").runs(handler)
    assert (
        response_strategy.execute_handler(dynamic, invocation) is handler.return_value
    ), "Handler response replaced"
    handler.assert_called_once_with(invocation)


def test_sensitive_query_value_boundaries() -> None:
    """Mask whole primary values and individual secondary values before fragments."""
    url = "https://host/?flag&token=abc;d&x=y;password=hi;z=k&token=end#token=no"
    spans = redaction._iter_sensitive_query_spans(url)
    assert [url[start:end] for start, end in spans] == ["abc;d", "hi", "end"], (
        "Incorrect sensitive spans"
    )
    assert redaction.mask_sensitive_positions(["flag", "value"], ["--token"]) == [
        "flag",
        "<redacted>",
    ], "Dangling option leaked its value"
