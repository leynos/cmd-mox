"""Unit tests for the plugin's teardown error value and shared formatter."""

from __future__ import annotations

import pytest

from cmd_mox._pytest_teardown_errors import (
    TeardownError,
    _aggregate_teardown_errors,
    _format_teardown_failure,
)


class _BoomError(Exception):
    """Marker exception for formatting expectations."""


def test_aggregate_teardown_errors_labels_present_stages() -> None:
    """Only captured errors join the aggregate, in teardown order."""
    verify_error = _BoomError("verify")
    exit_error = OSError("cleanup")

    assert not _aggregate_teardown_errors(None, None), "no errors must be omitted"
    assert _aggregate_teardown_errors(verify_error, None) == [
        TeardownError("verification", verify_error)
    ], "verification must be first"
    assert _aggregate_teardown_errors(verify_error, exit_error) == [
        TeardownError("verification", verify_error),
        TeardownError("cleanup", exit_error),
    ], "both stages must retain their errors"


def test_teardown_error_describes_stage_and_exception() -> None:
    """One error uses the same stage and exception format in every report."""
    error = TeardownError("verification", _BoomError("boom"))

    assert error.describe() == "verification: _BoomError: boom", (
        "the stage and exception must be unambiguous"
    )


def test_format_teardown_failure_rejects_empty_errors() -> None:
    """The formatter requires a captured teardown error."""
    with pytest.raises(ValueError, match="at least one teardown error"):
        _format_teardown_failure([], nodeid="suite::test")


@pytest.mark.parametrize(
    ("errors", "nodeid", "expected"),
    [
        pytest.param(
            [TeardownError("verification", _BoomError("boom"))],
            None,
            "cmd_mox teardown failure: verification: _BoomError: boom",
            id="single-without-node",
        ),
        pytest.param(
            [TeardownError("verification", _BoomError("boom"))],
            "suite::test",
            "cmd_mox teardown failure for suite::test: verification: _BoomError: boom",
            id="single-with-node",
        ),
        pytest.param(
            [TeardownError("cleanup", OSError("exit boom"))],
            "suite::test",
            "cmd_mox teardown failure for suite::test: cleanup: OSError: exit boom",
            id="cleanup-with-node",
        ),
        pytest.param(
            [
                TeardownError("verification", _BoomError("boom")),
                TeardownError("cleanup", OSError("exit boom")),
            ],
            "suite::test",
            "cmd_mox teardown failure for suite::test: "
            "verification: _BoomError: boom; cleanup: OSError: exit boom",
            id="combined-with-node",
        ),
        pytest.param(
            [
                TeardownError("verification", _BoomError("boom")),
                TeardownError("cleanup", OSError("exit boom")),
            ],
            None,
            "cmd_mox teardown failure: "
            "verification: _BoomError: boom; cleanup: OSError: exit boom",
            id="combined-without-node",
        ),
    ],
)
def test_format_teardown_failure_uses_one_template(
    errors: list[TeardownError], nodeid: str | None, expected: str
) -> None:
    """Single and combined errors use one message shape with one node id."""
    assert _format_teardown_failure(errors, nodeid=nodeid) == expected, (
        "the formatted teardown message must match the common template"
    )
