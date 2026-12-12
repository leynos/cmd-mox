"""Aggregate and format cmd-mox pytest teardown failures.

This private module holds the error-collection and message-formatting helpers
used by :mod:`cmd_mox.pytest_plugin` when it reports verification and cleanup
failures during the teardown phase. The plugin imports
``_aggregate_teardown_errors`` and ``_format_teardown_failure``;
``tests/test_pytest_plugin_formatting.py`` exercises them directly. The module
has no public API.
"""

from __future__ import annotations


def _aggregate_teardown_errors(
    verify_error: Exception | None, exit_error: Exception | None
) -> list[tuple[str, Exception]]:
    """Collect teardown errors for aggregation and reporting.

    Parameters
    ----------
    verify_error, exit_error : Exception or None
        Errors captured during verification and controller cleanup.

    Returns
    -------
    list[tuple[str, Exception]]
        Non-``None`` errors labelled by teardown stage.
    """
    errors: list[tuple[str, Exception]] = []
    if verify_error is not None:
        errors.append(("verification", verify_error))
    if exit_error is not None:
        errors.append(("cleanup", exit_error))
    return errors


def _format_teardown_failure(
    errors: list[tuple[str, Exception]], *, nodeid: str | None = None
) -> str:
    """Format an aggregated error message for pytest failures.

    Parameters
    ----------
    errors : list[tuple[str, Exception]]
        Stage-labelled teardown errors.
    nodeid : str, optional
        Pytest node identifier to include in the message.

    Returns
    -------
    str
        Human-readable failure message.
    """
    if not errors:
        return "cmd_mox teardown failure"
    if len(errors) == 1:
        return _format_single_error(errors[0], nodeid=nodeid)
    return _format_multiple_errors(errors, nodeid=nodeid)


def _format_single_error(error: tuple[str, Exception], *, nodeid: str | None) -> str:
    """Render a message when exactly one teardown stage failed.

    Parameters
    ----------
    error : tuple[str, Exception]
        Stage label and captured exception.
    nodeid : str or None
        Pytest node identifier to include when available.

    Returns
    -------
    str
        Formatted single-error message.
    """
    stage, err = error
    if stage == "cleanup":
        base = "cmd_mox fixture cleanup failed"
        if nodeid:
            base += f" for {nodeid}"
        return f"{base}: {type(err).__name__}: {err}"
    base = f"cmd_mox {stage}"
    if nodeid:
        base += f" for {nodeid}"
    return f"{base} {type(err).__name__}: {err}"


def _format_multiple_errors(
    errors: list[tuple[str, Exception]], *, nodeid: str | None
) -> str:
    """Render a combined error message for multiple teardown failures.

    Parameters
    ----------
    errors : list[tuple[str, Exception]]
        Stage-labelled teardown errors.
    nodeid : str or None
        Pytest node identifier to include when available.

    Returns
    -------
    str
        Formatted aggregate message.
    """
    parts: list[str] = []
    for stage, err in errors:
        if stage == "cleanup" and nodeid:
            parts.append(f"{stage} for {nodeid} {type(err).__name__}: {err}")
        else:
            parts.append(f"{stage} {type(err).__name__}: {err}")
    joined = "; ".join(parts)
    if nodeid:
        return f"cmd_mox teardown failure for {nodeid}: {joined}"
    return f"cmd_mox teardown failure: {joined}"
