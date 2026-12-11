"""Tests for verification-failure notes attached by the pytest plugin manager."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

import pytest

from cmd_mox import pytest_plugin
from cmd_mox.pytest_plugin import (
    STASH_CALL_EXCEPTION,
    STASH_CALL_FAILED,
    _CmdMoxManager,
)
from tests.helpers.pytest_plugin_stubs import (
    StubConfig,
    StubNode,
    StubRequest,
    assert_teardown_sections,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True)
class _FrozenBodyError(Exception):
    """Exception whose frozen dataclass rejects note attachment."""

    reason: str


def _runtime_body_error() -> Exception:
    """Return an ordinary mutable body exception."""
    return RuntimeError("body boom")


def _frozen_body_error() -> Exception:
    """Return a frozen dataclass body exception that rejects notes."""
    return _FrozenBodyError("body boom")


@pytest.mark.parametrize(
    ("body_error_factory", "expects_note"),
    [
        pytest.param(_runtime_body_error, True, id="mutable-exception"),
        pytest.param(_frozen_body_error, False, id="frozen-exception"),
    ],
)
def test_exit_notes_verification_failure_on_stashed_call_exception(
    *,
    make_manager: cabc.Callable[..., _CmdMoxManager],
    body_error_factory: cabc.Callable[[], Exception],
    expects_note: bool,
) -> None:
    """A suppressed verification failure is noted when the type allows."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)
    body_error = body_error_factory()

    manager.enter()
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = body_error

    manager.exit(body_failed=False)

    if expects_note:
        assert body_error.__notes__ == [
            "cmd-mox verification also failed: verify boom"
        ], "Assertion failed"
    else:
        assert not hasattr(body_error, "__notes__"), "Assertion failed"
    assert_teardown_sections(
        node, ("teardown", "cmd_mox verification", "RuntimeError: verify boom")
    )
    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"


def test_exit_prefers_fixture_exception_for_verification_note(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """The exception thrown through the fixture wins over the stashed one."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)
    stashed_error = RuntimeError("stashed body boom")
    fixture_error = ValueError("fixture body boom")

    manager.enter()
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = stashed_error

    manager.exit(body_failed=True, body_exception=fixture_error)

    assert fixture_error.__notes__ == [
        "cmd-mox verification also failed: verify boom"
    ], "Assertion failed"
    assert not getattr(stashed_error, "__notes__", []), "Assertion failed"
    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"


def test_exit_adds_no_note_when_cleanup_fails(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A visible cleanup failure leaves the body exception unannotated."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_exit=True, raise_on_verify=True)
    body_error = RuntimeError("body boom")

    manager.enter()
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = body_error

    with pytest.raises(pytest.fail.Exception):
        manager.exit(body_failed=False)

    assert not getattr(body_error, "__notes__", []), "Assertion failed"
    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"


def test_exit_adds_no_note_when_verification_succeeds(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Successful verification leaves the body exception untouched."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)
    body_error = RuntimeError("body boom")

    manager.enter()
    manager.exit(body_failed=True, body_exception=body_error)

    assert not getattr(body_error, "__notes__", []), "Assertion failed"


def test_exit_before_enter_clears_call_failure_stash(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """The unentered early return still consumes both call-stage entries."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request)
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = RuntimeError("stashed body boom")

    manager.exit(body_failed=True, body_exception=RuntimeError("body boom"))

    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"


def test_read_call_failure_does_not_clear_stash(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Reading call-stage state leaves both stash entries in place."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request)
    body_error = RuntimeError("body boom")
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = body_error

    call_failed, call_exception = manager._read_call_failure()

    assert call_failed, "Assertion failed"
    assert call_exception is body_error, "Assertion failed"
    assert node.stash[STASH_CALL_FAILED] is True, "Assertion failed"
    assert node.stash[STASH_CALL_EXCEPTION] is body_error, "Assertion failed"


def test_consume_call_failure_clears_stash(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Consuming call-stage state clears both stash entries."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request)
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = RuntimeError("body boom")

    manager._consume_call_failure()

    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"


def test_teardown_releases_call_failure_stash() -> None:
    """The teardown hook clears state for items without a cmd_mox manager."""
    node = StubNode()
    node.stash[STASH_CALL_FAILED] = True
    node.stash[STASH_CALL_EXCEPTION] = RuntimeError("body boom")

    generator = pytest_plugin.pytest_runtest_teardown(
        typ.cast("pytest.Item", node), None
    )
    next(generator)
    generator.close()

    assert STASH_CALL_FAILED not in node.stash, "Assertion failed"
    assert STASH_CALL_EXCEPTION not in node.stash, "Assertion failed"
