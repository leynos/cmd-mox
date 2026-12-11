"""Unit tests for the plugin's teardown failure formatters.

The tests pin the exact single-stage and combined messages produced by
``_format_single_error()``, ``_format_multiple_errors()``, and
``_format_teardown_failure()``. They complement the manager teardown tests,
which assert the same messages through ``_CmdMoxManager.exit()``; here the
formatters are called directly so each message shape is isolated.
"""

from __future__ import annotations

import typing as typ

import pytest

from cmd_mox.pytest_plugin import (
    _format_multiple_errors,
    _format_single_error,
    _format_teardown_failure,
)


class _BoomError(Exception):
    """Marker exception for formatting expectations."""


_VERIFY: typ.Final[tuple[str, Exception]] = ("verification", _BoomError("boom"))
_CLEANUP: typ.Final[tuple[str, Exception]] = ("cleanup", OSError("exit boom"))
_SECOND_VERIFY: typ.Final[tuple[str, Exception]] = (
    "verification",
    RuntimeError("second"),
)


@pytest.mark.parametrize(
    ("error", "nodeid", "expected"),
    [
        pytest.param(
            _VERIFY,
            None,
            "cmd_mox verification _BoomError: boom",
            id="verification-only",
        ),
        pytest.param(
            _VERIFY,
            "suite::test",
            "cmd_mox verification for suite::test _BoomError: boom",
            id="verification-with-node",
        ),
        pytest.param(
            _CLEANUP,
            None,
            "cmd_mox fixture cleanup failed: OSError: exit boom",
            id="cleanup-only",
        ),
        pytest.param(
            _CLEANUP,
            "suite::test",
            ("cmd_mox fixture cleanup failed for suite::test: OSError: exit boom"),
            id="cleanup-with-node",
        ),
    ],
)
def test_format_single_error_includes_stage_and_node(
    error: tuple[str, Exception],
    nodeid: str | None,
    expected: str,
) -> None:
    """Single-stage failures name the stage and optional node context."""
    message = _format_single_error(error, nodeid=nodeid)

    assert message == expected, "single-error message must be exact"


@pytest.mark.parametrize(
    ("errors", "nodeid", "expected"),
    [
        pytest.param(
            [_VERIFY, _CLEANUP],
            None,
            (
                "cmd_mox teardown failure: verification _BoomError: boom; "
                "cleanup OSError: exit boom"
            ),
            id="combined-without-node",
        ),
        pytest.param(
            [_VERIFY, _CLEANUP],
            "suite::test",
            (
                "cmd_mox teardown failure for suite::test: "
                "verification _BoomError: boom; "
                "cleanup for suite::test OSError: exit boom"
            ),
            id="combined-with-node",
        ),
        pytest.param(
            [_VERIFY, _SECOND_VERIFY],
            "suite::test",
            (
                "cmd_mox teardown failure for suite::test: "
                "verification _BoomError: boom; "
                "verification RuntimeError: second"
            ),
            id="node-context-only-on-cleanup",
        ),
    ],
)
def test_format_multiple_errors_labels_each_stage(
    errors: list[tuple[str, Exception]],
    nodeid: str | None,
    expected: str,
) -> None:
    """Combined failures label each stage and add node context per stage."""
    message = _format_multiple_errors(errors, nodeid=nodeid)

    assert message == expected, "combined message must be exact"


def test_format_teardown_failure_delegates_single_errors() -> None:
    """One stage uses the single-error formatter unchanged."""
    message = _format_teardown_failure([_VERIFY], nodeid="suite::test")

    assert message == ("cmd_mox verification for suite::test _BoomError: boom"), (
        "single-error delegation must preserve the message"
    )


def test_format_teardown_failure_delegates_multiple_errors() -> None:
    """Two stages use the combined formatter unchanged."""
    message = _format_teardown_failure([_VERIFY, _CLEANUP], nodeid="suite::test")

    assert message == (
        "cmd_mox teardown failure for suite::test: "
        "verification _BoomError: boom; "
        "cleanup for suite::test OSError: exit boom"
    ), "combined delegation must preserve the message"
