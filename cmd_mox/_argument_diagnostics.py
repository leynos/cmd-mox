"""Render argument comparisons for spy assertion diagnostics."""

from __future__ import annotations

import typing as typ

from ._argument_redaction import sensitive_positions
from .domain import REDACTED_VALUE, format_args

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc

_INLINE_KEY_FORBIDDEN_CHARS: typ.Final[frozenset[str]] = frozenset("/?&;: ")


def _is_inline_redacted_form(value: str) -> bool:
    """Return whether *value* is a ``KEY=<redacted>`` diagnostic form.

    Returns
    -------
    bool
        ``True`` for the whole mask token or a non-URL key followed by the
        token, where retaining the key is useful and safe.
    """
    if value == REDACTED_VALUE:
        return True
    key, separator, suffix = value.partition("=")
    return (
        bool(separator)
        and suffix == REDACTED_VALUE
        and bool(key)
        and not any(char in key for char in _INLINE_KEY_FORBIDDEN_CHARS)
    )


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
        The tuple's ``repr`` with sensitive values masked. Only the whole mask
        token or an inline ``KEY=<redacted>`` form that the local redactor
        changed keeps its shape; URL forms and every other partially redacted
        value at an opposite-sensitive position are replaced entirely. The
        tuple wrapper preserves the trailing comma of a singleton.
    """
    raw_args = list(args)
    safe_args = format_args(command, raw_args)
    if other_args is not None:
        positions = sensitive_positions(other_args, command=command)
        safe_args = [
            value
            if index not in positions
            or (raw_args[index] != value and _is_inline_redacted_form(value))
            else REDACTED_VALUE
            for index, value in enumerate(safe_args)
        ]
    return repr(tuple(safe_args))
