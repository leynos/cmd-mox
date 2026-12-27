"""Correlated, payload-free passthrough timing across the shim boundary."""

from __future__ import annotations

import pytest

from cmd_mox import CmdMox, Invocation, Response
from cmd_mox import _shim_runtime as shim
from cmd_mox.ipc import _observability


@pytest.mark.requires_unix_sockets
def test_passthrough_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the shim and controller together with only the launch and IPC replaced."""
    with CmdMox() as mox:
        spy = mox.spy("private-command").passthrough()
        invocation = Invocation(
            command="private-command",
            args=["private-argument"],
            stdin="private-input",
            env={"PRIVATE_KEY": "private-value"},
        )
        monkeypatch.setattr(
            shim,
            "_run_real_command",
            lambda *a, **kw: Response(stdout="private-output"),
        )
        monkeypatch.setattr(
            shim,
            "report_passthrough_result",
            lambda result, **kw: mox._handle_passthrough_result(result),
        )
        with _observability.capture_ipc_events() as events:
            response = mox._prepare_passthrough(spy, invocation)
            shim._handle_passthrough(invocation, response, timeout=5.0)
    spans = [event for event in events if event.operation.startswith("passthrough.")]
    assert [event.operation for event in spans] == [
        "passthrough.prepare",
        "passthrough.execute",
        "passthrough.finalize",
    ], "Missing or reordered passthrough phases"
    directive = response.passthrough
    assert directive is not None, "Preparation did not return a directive"
    assert directive.invocation_id, "Preparation did not generate an identifier"
    for span in spans:
        assert span.correlation_id == directive.invocation_id, "Lost request identity"
        assert span.duration_ms is not None, "Missing timing"
        assert span.duration_ms >= 0, "Invalid timing"
        assert span.outcome == "success", "Unexpected phase failure"
        assert "private" not in str(span.as_extra()).lower(), "Sensitive span field"


@pytest.mark.requires_unix_sockets
def test_rejected_preparation_span() -> None:
    """Suppress unbounded identifiers and error details when preparation fails."""
    from cmd_mox.errors import UnexpectedCommandError

    with CmdMox() as mox:
        spy = mox.spy("echo").with_env({"KEY": "private"}).passthrough()
        invocation = Invocation(
            command="echo",
            args=[],
            stdin="",
            env={"KEY": "other"},
            invocation_id="bad\nid",
        )
        with (
            _observability.capture_ipc_events() as events,
            pytest.raises(UnexpectedCommandError, match="conflicting environment"),
        ):
            mox._prepare_passthrough(spy, invocation)
    [span] = [event for event in events if event.operation == "passthrough.prepare"]
    assert span.outcome == "error", "Failed preparation must close its span"
    assert span.correlation_id is None, "Invalid identifier retained"
    assert "private" not in str(span.as_extra()), "Error detail escaped"
