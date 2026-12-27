"""Represent and format verification and cleanup failures from pytest teardown."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

type TeardownStage = typ.Literal["verification", "cleanup"]


@dc.dataclass(frozen=True, slots=True)
class TeardownError:
    """One captured failure from a named teardown stage.

    Parameters
    ----------
    stage : TeardownStage
        The operation that failed.
    error : Exception
        The original exception from that operation.
    """

    stage: TeardownStage
    error: Exception

    def describe(self) -> str:
        """Return the stage and exception for a report section or message.

        Returns
        -------
        str
            A concise description with the exception class and message.
        """
        return f"{self.stage}: {type(self.error).__name__}: {self.error}"


def _aggregate_teardown_errors(
    verify_error: Exception | None, exit_error: Exception | None
) -> list[TeardownError]:
    """Collect present errors in verification-then-cleanup order."""
    errors: list[TeardownError] = []
    if verify_error is not None:
        errors.append(TeardownError("verification", verify_error))
    if exit_error is not None:
        errors.append(TeardownError("cleanup", exit_error))
    return errors


def _format_teardown_failure(
    errors: list[TeardownError], *, nodeid: str | None = None
) -> str:
    """Format one or more teardown errors with a single message template."""
    if not errors:
        msg = "at least one teardown error is required"
        raise ValueError(msg)
    prefix = "cmd_mox teardown failure"
    if nodeid:
        prefix += f" for {nodeid}"
    return f"{prefix}: {'; '.join(error.describe() for error in errors)}"
