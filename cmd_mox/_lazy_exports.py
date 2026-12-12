"""Lazy resolution of optional package exports.

This module defers the import of the pytest fixture so that :mod:`cmd_mox`
imports without pytest installed. :mod:`cmd_mox` calls
:func:`load_cmd_mox_fixture` from its module ``__getattr__`` when a caller
requests ``cmd_mox_fixture``. If pytest is unavailable, the helper raises
``RuntimeError`` with an install hint.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def load_cmd_mox_fixture() -> cabc.Callable[..., object]:
    """Import the pytest fixture callable without requiring pytest at import.

    Returns
    -------
    collections.abc.Callable[..., object]
        The ``cmd_mox`` pytest fixture.

    Raises
    ------
    RuntimeError
        If pytest is unavailable.
    """
    try:
        from .pytest_plugin import cmd_mox as fixture
    except ModuleNotFoundError as exc:  # pytest optional at runtime
        msg = "cmd_mox_fixture requires pytest; install 'pytest' to use the fixture."
        raise RuntimeError(msg) from exc
    return fixture
