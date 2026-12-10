"""Render argument comparisons for spy assertion diagnostics."""

from __future__ import annotations

import typing as typ

from ._argument_redaction import sensitive_positions
from .domain import REDACTED_VALUE, format_args

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc


def render_argument_side(
    command: str,
    args: cabc.Sequence[str],
    *,
    actual_args: cabc.Sequence[str],
    expected_args: cabc.Sequence[str],
) -> str:
    """Render one side of an argument comparison.

    Returns
    -------
    str
        The redacted tuple ``repr``, using the opposite tuple as the mask
        source.
    """
    other_args = expected_args if args is actual_args else actual_args
    return render_argument_tuple(command, args, other_args=other_args)


def render_argument_tuple(
    command: str,
    args: cabc.Sequence[str],
    *,
    other_args: cabc.Sequence[str] | None = None,
) -> str:
    """Return a redacted tuple ``repr`` for an argument mismatch.

    Parameters
    ----------
    command : str
        Command name used to classify sensitive option values.
    args : collections.abc.Sequence of str
        Argument tuple being rendered.
    other_args : collections.abc.Sequence of str or None
        The opposite tuple in the comparison. Its option names also mask this
        tuple at the same positions, because the two tuples may name the
        option differently.

    Returns
    -------
    str
        The tuple's ``repr`` with sensitive values masked. Every position the
        opposite tuple marks sensitive is replaced entirely by the mask token,
        so no raw prefix can survive from a partially redacted or key-shaped
        value. The tuple wrapper preserves the trailing comma of a singleton.
    """
    safe_args = format_args(command, args)
    if other_args is not None:
        positions = sensitive_positions(other_args, command=command)
        safe_args = [
            REDACTED_VALUE if index in positions else value
            for index, value in enumerate(safe_args)
        ]
    return repr(tuple(safe_args))
