"""Unit tests for :mod:`cmd_mox.controller` - basic functionality."""

from __future__ import annotations

import os
import typing as typ

import pytest

from cmd_mox.controller import CmdMox
from cmd_mox.ipc import Invocation, PassthroughResult
from cmd_mox.test_doubles import CommandDouble, DoubleKind
from cmd_mox.unittests._env_helpers import shim_path

pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:  # pragma: no cover - typing only
    import collections.abc as cabc
    import subprocess


def test_cmdmox_stub_records_invocation(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Stubbed command returns configured output and journal records call."""
    original_path = os.environ["PATH"]
    mox = CmdMox()
    mox.stub("hello").returns(stdout="hi")
    mox.__enter__()
    mox.replay()

    cmd_path = shim_path(mox.environment, "hello")
    result = run([str(cmd_path)])
    mox.verify()

    assert result.stdout.strip() == "hi"
    assert len(mox.journal) == 1
    assert mox.journal[0].command == "hello"
    assert os.environ["PATH"] == original_path


def test_factory_methods_create_distinct_objects() -> None:
    """CmdMox factories return CommandDouble instances tagged with their kind."""
    mox = CmdMox()
    stub = mox.stub("a")
    mock = mox.mock("b")
    spy = mox.spy("c")

    assert isinstance(stub, CommandDouble)
    assert isinstance(mock, CommandDouble)
    assert isinstance(spy, CommandDouble)
    assert stub.kind is DoubleKind.STUB
    assert mock.kind is DoubleKind.MOCK
    assert spy.kind is DoubleKind.SPY


def test_mock_idempotency() -> None:
    """Repeated calls to mock() with the same name return the same object."""
    mox = CmdMox()
    m1 = mox.mock("foo")
    m2 = mox.mock("foo")
    assert m1 is m2


def test_stub_idempotency() -> None:
    """Repeated calls to stub() with the same name return the same object."""
    mox = CmdMox()
    s1 = mox.stub("bar")
    s2 = mox.stub("bar")
    assert s1 is s2


def test_spy_idempotency() -> None:
    """Repeated calls to spy() with the same name return the same object."""
    mox = CmdMox()
    s1 = mox.spy("bar")
    s2 = mox.spy("bar")
    assert s1 is s2


def test_double_kind_mismatch() -> None:
    """Requesting a different kind for an existing double raises ``ValueError``."""
    mox = CmdMox()
    mox.stub("foo")
    with pytest.raises(ValueError, match="registered as stub"):
        mox.mock("foo")


def test_mock_and_spy_invocations(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Mock and spy commands record calls and verify correctly."""
    mox = CmdMox()
    mox.mock("hello").returns(stdout="hi")
    mox.spy("world").returns(stdout="earth")
    mox.__enter__()
    mox.replay()

    cmd_hello = shim_path(mox.environment, "hello")
    cmd_world = shim_path(mox.environment, "world")
    res1 = run([str(cmd_hello)])
    res2 = run([str(cmd_world)])

    mox.verify()

    assert res1.stdout.strip() == "hi"
    assert res2.stdout.strip() == "earth"
    assert len(mox.journal) == 2
    assert mox.mocks["hello"].invocations[0].command == "hello"
    assert mox.spies["world"].invocations[0].command == "world"


def test_invocation_order_multiple_calls(
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Multiple calls are recorded in order."""
    mox = CmdMox()
    mox.mock("hello").returns(stdout="hi").times(2)
    mox.spy("world").returns(stdout="earth")
    mox.__enter__()
    mox.replay()

    cmd_hello = shim_path(mox.environment, "hello")
    cmd_world = shim_path(mox.environment, "world")
    run([str(cmd_hello)])
    run([str(cmd_world)])
    run([str(cmd_hello)])

    mox.verify()

    assert [inv.command for inv in mox.journal] == ["hello", "world", "hello"]
    assert len(mox.mocks["hello"].invocations) == 2
    assert len(mox.spies["world"].invocations) == 1


def test_is_recording_property() -> None:
    """is_recording is True for mocks and spies, False for stubs."""
    mox = CmdMox()
    stub = mox.stub("a")
    mock = mox.mock("b")
    spy = mox.spy("c")

    assert not stub.is_recording
    assert mock.is_recording
    assert spy.is_recording


def test_record_invocation_applies_the_recording_rule() -> None:
    """record_invocation appends only for mocks and spies."""
    mox = CmdMox()
    stub = mox.stub("stub")
    mock = mox.mock("mock")
    spy = mox.spy("spy")
    invocation = Invocation(command="stub", args=[], stdin="", env={})

    stub.record_invocation(invocation)
    mock.record_invocation(invocation)
    spy.record_invocation(invocation)

    assert stub.invocations == []
    assert mock.invocations == [invocation]
    assert spy.invocations == [invocation]


def test_stub_dispatch_keeps_invocation_history_empty() -> None:
    """A regular stub dispatch records only in the controller journal."""
    with CmdMox() as mox:
        stub = mox.stub("regular").returns(stdout="ok")
        invocation = Invocation(command="regular", args=[], stdin="", env={})

        response = mox._handle_invocation(invocation)

        assert response.stdout == "ok"
        assert stub.invocations == []
        assert [recorded.command for recorded in mox.journal] == ["regular"]


def test_stub_passthrough_result_keeps_invocation_history_empty() -> None:
    """A stub on the passthrough-result path records only in the journal."""
    with CmdMox() as mox:
        stub = mox.stub("passthrough").returns()
        invocation = Invocation(command="passthrough", args=[], stdin="", env={})
        prepared = mox._prepare_passthrough(stub, invocation)
        directive = prepared.passthrough
        assert directive is not None

        result = PassthroughResult(
            invocation_id=directive.invocation_id,
            stdout="out",
            stderr="",
            exit_code=0,
        )
        response = mox._handle_passthrough_result(result)

        assert response.stdout == "out"
        assert stub.invocations == []
        assert [recorded.command for recorded in mox.journal] == ["passthrough"]
