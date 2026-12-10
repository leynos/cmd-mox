"""Render argument comparisons for spy assertion diagnostics."""

from __future__ import annotations

import typing as typ

from ._argument_redaction import sensitive_positions
from .domain import REDACTED_VALUE, format_args

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc


def _is_inline_key_name(key: str) -> bool:
    """Return whether *key* looks like an option or environment key name.

    Returns
    -------
    bool
        ``True`` for a dash-prefixed option or an identifier, which are the
        shapes the redactor treats as key names rather than opaque content.
    """
    if key.startswith("-"):
        return len(key) > 1 and all(char.isalnum() or char in "_-" for char in key[1:])
    return key.isidentifier()


def _is_inline_redacted_form(value: str) -> bool:
    """Return whether *value* is a ``KEY=<redacted>`` diagnostic form.

    Returns
    -------
    bool
        ``True`` for the whole mask token or an option/identifier key followed
        by the token, where retaining the key is useful and the retained text
        is independently recognizable as a key name.
    """
    if value == REDACTED_VALUE:
        return True
    key, separator, suffix = value.partition("=")
    return bool(separator) and suffix == REDACTED_VALUE and _is_inline_key_name(key)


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
