"""Teardown failure handling for the internal cmd_mox pytest plugin manager."""

from __future__ import annotations

import logging
import typing as typ

import pytest

from cmd_mox import pytest_plugin
from cmd_mox.pytest_plugin import STASH_CALL_FAILED, _CmdMoxManager
from tests.helpers.pytest_plugin_stubs import (
    StubConfig,
    StubMox,
    StubNode,
    StubRequest,
    assert_teardown_sections,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _NodeWithoutReportSection:
    """Minimal pytest node that exposes no ``add_report_section`` hook."""

    __slots__ = ("nodeid", "stash")

    def __init__(self) -> None:
        """Create a node with stash support and a public identifier."""
        self.nodeid = "test::no-sections"
        self.stash = pytest.Stash()

    def get_closest_marker(self, name: str) -> None:
        """Report that the node carries no marker."""
        del name


@pytest.mark.parametrize("mode", ["explicit-node", "request-node"])
def test_exit_cmd_mox_cleanup_error_handling(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    mode: str,
) -> None:
    """Cleanup errors fail the test and emit teardown sections across scenarios."""
    if mode == "explicit-node":
        node = StubNode()
        request = StubRequest(config=StubConfig(), node=node)
    else:
        request = StubRequest(config=StubConfig())
        node = request.node

    manager = make_manager(request, raise_on_exit=True)

    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=True)

    expected = f"cmd_mox fixture cleanup failed for {node.nodeid}: OSError: exit boom"
    assert str(excinfo.value) == expected, "cleanup message must be exact"
    assert_teardown_sections(
        node, ("teardown", "cmd_mox cleanup", "OSError: exit boom")
    )


def test_exit_cmd_mox_fails_on_verify_error_when_body_passes(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Verification errors fail the test when the body succeeded."""
    request = StubRequest(config=StubConfig())
    node = request.node
    manager = make_manager(request, raise_on_verify=True)

    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    expected = f"cmd_mox verification for {node.nodeid} RuntimeError: verify boom"
    assert str(excinfo.value) == expected, "verification message must be exact"
    assert_teardown_sections(
        node, ("teardown", "cmd_mox verification", "RuntimeError: verify boom")
    )


def test_exit_cmd_mox_reports_both_verify_and_cleanup_errors(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Combined teardown failures report both verification and cleanup issues."""
    request = StubRequest(config=StubConfig())
    node = request.node
    manager = make_manager(request, raise_on_exit=True, raise_on_verify=True)

    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    expected = (
        f"cmd_mox teardown failure for {node.nodeid}: "
        "verification RuntimeError: verify boom; "
        f"cleanup for {node.nodeid} OSError: exit boom"
    )
    assert str(excinfo.value) == expected, "combined message must be exact"
    assert_teardown_sections(
        node,
        ("teardown", "cmd_mox verification", "RuntimeError: verify boom"),
        ("teardown", "cmd_mox cleanup", "OSError: exit boom"),
    )


def test_exit_cmd_mox_logs_verification_context(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verification failures log the traceback with node context."""
    caplog.set_level(logging.ERROR, logger=pytest_plugin.__name__)
    request = StubRequest(config=StubConfig())
    manager = make_manager(request, raise_on_verify=True)

    manager.enter()

    with pytest.raises(pytest.fail.Exception):
        manager.exit(body_failed=False)

    records = [r for r in caplog.records if r.name == pytest_plugin.__name__]
    assert len(records) == 1, f"expected one log record, got {records!r}"
    record = records[0]
    assert record.levelno == logging.ERROR, "failure must log at ERROR"
    assert record.getMessage() == (
        f"cmd_mox verification failed for {request.node.nodeid}"
    ), "the log message must name the failing node"
    assert record.exc_info is not None, "the verification traceback must be logged"
    assert isinstance(record.exc_info[1], RuntimeError), record.exc_info


def test_exit_cmd_mox_logs_cleanup_context(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cleanup failures log the traceback with node context."""
    caplog.set_level(logging.ERROR, logger=pytest_plugin.__name__)
    request = StubRequest(config=StubConfig())
    manager = make_manager(request, raise_on_exit=True)

    manager.enter()

    with pytest.raises(pytest.fail.Exception):
        manager.exit(body_failed=False)

    records = [r for r in caplog.records if r.name == pytest_plugin.__name__]
    assert len(records) == 1, f"expected one log record, got {records!r}"
    record = records[0]
    assert record.levelno == logging.ERROR, "failure must log at ERROR"
    assert record.getMessage() == (
        f"Error during cmd_mox fixture cleanup for {request.node.nodeid}"
    ), "the log message must name the failing node"
    assert record.exc_info is not None, "the cleanup traceback must be logged"
    assert isinstance(record.exc_info[1], OSError), record.exc_info


def test_stashed_false_is_consumed_and_does_not_suppress_verification(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A recorded ``False`` is not a call failure and is still consumed."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)
    manager.enter()
    node.stash[STASH_CALL_FAILED] = False

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    expected = f"cmd_mox verification for {node.nodeid} RuntimeError: verify boom"
    assert str(excinfo.value) == expected, "a stashed False must not suppress"
    assert STASH_CALL_FAILED not in node.stash, "the stash entry must be consumed"


def test_missing_report_section_hook_still_fails_the_test(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-callable ``add_report_section`` still reports the failure."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)
    manager.enter()
    monkeypatch.setattr(StubNode, "add_report_section", None, raising=False)

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    expected = f"cmd_mox verification for {node.nodeid} RuntimeError: verify boom"
    assert str(excinfo.value) == expected, "the teardown failure must be exact"
    assert not node.sections, "no sections can be recorded without the hook"


def test_node_without_report_section_attribute_still_fails_the_test(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A node that exposes no section hook at all still reports the failure."""
    node = _NodeWithoutReportSection()
    request = StubRequest(
        config=StubConfig(),
        node=typ.cast("StubNode", node),
    )
    manager = make_manager(request, raise_on_verify=True)
    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    expected = f"cmd_mox verification for {node.nodeid} RuntimeError: verify boom"
    assert str(excinfo.value) == expected, "the teardown failure must be exact"


def test_both_teardown_errors_after_body_failure_report_in_order(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A body failure never hides cleanup, and verification comes first."""
    request = StubRequest(config=StubConfig())
    node = request.node
    manager = make_manager(request, raise_on_exit=True, raise_on_verify=True)
    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=True)

    expected = (
        f"cmd_mox teardown failure for {node.nodeid}: "
        "verification RuntimeError: verify boom; "
        f"cleanup for {node.nodeid} OSError: exit boom"
    )
    assert str(excinfo.value) == expected, "the combined message must be exact"
    assert_teardown_sections(
        node,
        ("teardown", "cmd_mox verification", "RuntimeError: verify boom"),
        ("teardown", "cmd_mox cleanup", "OSError: exit boom"),
    )


def test_exit_is_idempotent_after_failing_teardown(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A second exit after both teardown stages failed does no more work."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request, raise_on_exit=True, raise_on_verify=True)
    manager.enter()

    with pytest.raises(pytest.fail.Exception):
        manager.exit(body_failed=False)

    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.verify_calls == 1, "verification must not run twice"
    assert len(stub.exit_calls) == 1, "cleanup must not run twice"


def test_missing_nodeid_uses_the_placeholder(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A node that exposes no identifier is reported under the placeholder."""
    node = StubNode()
    del node.nodeid
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_exit=True)
    manager.enter()

    with pytest.raises(pytest.fail.Exception) as excinfo:
        manager.exit(body_failed=False)

    assert str(excinfo.value) == (
        "cmd_mox fixture cleanup failed for <cmd_mox item>: OSError: exit boom"
    ), "the placeholder node identifier must appear in the message"


def test_exit_cmd_mox_is_idempotent_without_enter(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Calling exit before a successful enter is a no-op."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)

    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.exit_calls == [], "exit without enter must not clean up"
    assert stub.verify_calls == 0, "exit without enter must not verify"


def test_exit_cmd_mox_is_idempotent_after_teardown(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Repeated exit calls after teardown keep succeeding."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)

    manager.enter()
    manager.exit(body_failed=False)

    # A second exit should be a no-op and not trigger additional cleanup.
    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert len(stub.exit_calls) == 1, "Assertion failed"
