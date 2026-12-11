"""Deprecation shims for the legacy command-double aliases."""

from __future__ import annotations

import typing as typ
import warnings

if typ.TYPE_CHECKING:
    from .test_doubles import CommandDouble

_DEPRECATED_ALIASES: typ.Final[dict[str, str]] = {
    "StubCommand": "STUB",
    "MockCommand": "MOCK",
    "SpyCommand": "SPY",
}


def resolve_deprecated_alias(name: str) -> type[CommandDouble] | None:
    """Warn and return ``CommandDouble`` when *name* is a deprecated alias.

    Parameters
    ----------
    name : str
        Module attribute being resolved.

    Returns
    -------
    type[CommandDouble] or None
        The shared ``CommandDouble`` class for a deprecated alias name, or
        ``None`` when *name* is not an alias. The class is not cached, so every
        access warns.
    """
    kind_name = _DEPRECATED_ALIASES.get(name)
    if kind_name is None:
        return None
    from .test_doubles import CommandDouble

    warnings.warn(
        f"{name} is a deprecated alias of CommandDouble; use CommandDouble "
        f"and check double.kind is DoubleKind.{kind_name} instead. The alias "
        "is retained for one release and eligible for removal in the "
        "following release.",
        DeprecationWarning,
        stacklevel=3,
    )
    return CommandDouble


def deprecated_alias_getattr(name: str) -> type[CommandDouble]:
    """Resolve a deprecated alias name or raise ``AttributeError``.

    Parameters
    ----------
    name : str
        Module attribute being resolved.

    Returns
    -------
    type[CommandDouble]
        The shared ``CommandDouble`` class.

    Raises
    ------
    AttributeError
        If *name* is not a deprecated alias name.
    """
    alias = resolve_deprecated_alias(name)
    if alias is None:
        raise AttributeError(name)
    return alias
