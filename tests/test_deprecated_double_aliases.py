"""Tests for the deprecated StubCommand, MockCommand and SpyCommand aliases."""

from __future__ import annotations

import importlib
import typing as typ
import warnings
from pathlib import Path

import pytest

import cmd_mox
from cmd_mox.test_doubles import CommandDouble, DoubleKind

if typ.TYPE_CHECKING:
    from types import ModuleType

ALIASES = (
    ("StubCommand", DoubleKind.STUB),
    ("MockCommand", DoubleKind.MOCK),
    ("SpyCommand", DoubleKind.SPY),
)
ALIAS_IDS = ("stub-command", "mock-command", "spy-command")
ALIAS_NAMES = tuple(alias for alias, _ in ALIASES)
MODULE_NAMES = ("cmd_mox", "cmd_mox.test_doubles")
MODULE_IDS = ("package", "module")


@pytest.fixture(params=MODULE_NAMES, ids=MODULE_IDS)
def alias_module(request: pytest.FixtureRequest) -> ModuleType:
    """Yield each module that exposes the deprecated aliases."""
    return importlib.import_module(request.param)


@pytest.mark.parametrize(("alias", "kind"), ALIASES, ids=ALIAS_IDS)
def test_alias_access_warns_and_returns_command_double(
    alias_module: ModuleType,
    alias: str,
    kind: DoubleKind,
) -> None:
    """Each alias access warns and resolves to the shared CommandDouble class."""
    with pytest.warns(DeprecationWarning, match=alias) as record:
        resolved = getattr(alias_module, alias)

    assert resolved is CommandDouble, "the alias must resolve to CommandDouble"
    assert f"DoubleKind.{kind.name}" in str(record[0].message), (
        "the warning must name the replacement kind"
    )


@pytest.mark.parametrize("alias", ALIAS_NAMES)
def test_alias_warning_points_at_the_calling_code(
    alias_module: ModuleType,
    alias: str,
) -> None:
    """The warning is attributed to the code that accessed the alias."""
    with pytest.warns(DeprecationWarning, match=alias) as record:
        resolved = getattr(alias_module, alias)

    assert resolved is CommandDouble, "attribute access must return CommandDouble"
    assert Path(record[0].filename).resolve() == Path(__file__).resolve(), (
        "the warning must be attributed to the caller"
    )


def test_alias_access_is_not_cached(alias_module: ModuleType) -> None:
    """Repeated accesses warn each time rather than caching the class."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        first = alias_module.StubCommand
        second = alias_module.StubCommand

    assert first is second is CommandDouble, (
        "repeated access must keep returning CommandDouble"
    )
    assert len(caught) == 2, "each access must warn"


@pytest.mark.parametrize("module_name", MODULE_NAMES, ids=MODULE_IDS)
@pytest.mark.parametrize(("alias", "kind"), ALIASES, ids=ALIAS_IDS)
def test_named_import_warns(
    module_name: str,
    alias: str,
    kind: DoubleKind,
) -> None:
    """A named import from either path warns and binds CommandDouble."""
    namespace: dict[str, object] = {}
    with pytest.warns(DeprecationWarning, match=alias) as record:
        exec(  # ruff: ignore[exec-builtin] - named import under test
            f"from {module_name} import {alias}",
            namespace,
        )

    assert namespace[alias] is CommandDouble, f"{alias} must bind CommandDouble"
    assert any(f"DoubleKind.{kind.name}" in str(w.message) for w in record), (
        "the warning must name the replacement kind"
    )


def test_star_import_binds_no_deprecated_aliases() -> None:
    """A star import neither warns nor binds the deprecated aliases."""
    namespace: dict[str, object] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        exec("from cmd_mox import *", namespace)  # ruff: ignore[exec-builtin] - star import under test

    for alias in ALIAS_NAMES:
        assert alias not in namespace, f"{alias} must not be bound by a star import"


@pytest.mark.parametrize("module_name", MODULE_NAMES, ids=MODULE_IDS)
def test_unknown_attribute_raises_attribute_error(module_name: str) -> None:
    """An attribute that is neither an alias nor a submodule stays unknown."""
    module = importlib.import_module(module_name)
    missing = "not_a_double_alias"

    with pytest.raises(AttributeError, match="has no attribute") as excinfo:
        getattr(module, missing)

    assert str(excinfo.value) == (
        f"module {module_name!r} has no attribute {missing!r}"
    ), "the error must use the standard module attribute message"


def test_lazy_submodule_access_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-alias name still resolves its submodule without a warning."""
    monkeypatch.delitem(vars(cmd_mox), "record", raising=False)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        module = cmd_mox.record

    assert module is importlib.import_module("cmd_mox.record"), (
        "lazy submodule access must keep returning the module"
    )
