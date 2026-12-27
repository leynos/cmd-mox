"""Tests for the shim entrypoint."""

from __future__ import annotations

import pytest

from cmd_mox import shim
from cmd_mox.ipc import Invocation, Response


@pytest.mark.parametrize("is_windows", [False, True], ids=["posix", "windows"])
def test_main_anchors_deadline_and_executes(
    monkeypatch: pytest.MonkeyPatch, *, is_windows: bool
) -> None:
    """The shim entrypoint anchors one deadline and delegates.

    The deadline is anchored on every platform, so a Windows shim cannot grant
    each IPC step its own full timeout.
    """
    calls: list[object] = []
    monkeypatch.setattr(shim.path_utils, "IS_WINDOWS", is_windows)
    monkeypatch.setattr(shim.time, "monotonic", lambda: 100.0)

    monkeypatch.setattr(
        shim, "_resolve_command_name", lambda: calls.append("resolve") or "shim"
    )
    monkeypatch.setattr(
        shim, "_validate_environment", lambda: calls.append("validate") or 1.0
    )

    invocation = Invocation(
        command="shim", args=[], stdin="", env={}, invocation_id="bootstrap-id"
    )
    monkeypatch.setattr(
        shim,
        "_create_invocation",
        lambda name, timeout, *, deadline=None, dependencies=None: (
            calls.append(("create", name, timeout, deadline)) or invocation
        ),
    )

    response = Response(stdout="ok", stderr="", exit_code=0)
    monkeypatch.setattr(
        shim,
        "_execute_invocation",
        lambda inv, timeout, *, deadline: (
            calls.append(("execute", inv, timeout, deadline)) or response
        ),
    )
    monkeypatch.setattr(
        shim,
        "_write_response",
        lambda resp, *, correlation_id=None: calls.append((
            "write",
            resp,
            correlation_id,
        )),
    )

    shim.main()

    assert calls == [
        "resolve",
        "validate",
        (
            "create",
            "shim",
            1.0,
            101.0,
        ),
        (
            "execute",
            invocation,
            1.0,
            101.0,
        ),
        ("write", response, "bootstrap-id"),
    ], "shim startup steps did not run in the expected order"
