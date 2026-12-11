"""Tests that the legacy StubCommand, MockCommand and SpyCommand names are gone."""

from __future__ import annotations

import importlib

import pytest

import cmd_mox
from cmd_mox import test_doubles
from cmd_mox.test_doubles import CommandDouble

REMOVED_ALIASES = ("StubCommand", "MockCommand", "SpyCommand")
MODULE_NAMES = ("cmd_mox", "cmd_mox.test_doubles")
MODULE_IDS = ("package", "module")


@pytest.mark.parametrize("module_name", MODULE_NAMES, ids=MODULE_IDS)
@pytest.mark.parametrize("alias", REMOVED_ALIASES)
def test_removed_alias_attribute_raises(module_name: str, alias: str) -> None:
    """Attribute access raises the standard module error for every alias."""
    module = importlib.import_module(module_name)

    with pytest.raises(AttributeError, match="has no attribute") as excinfo:
        getattr(module, alias)

    assert str(excinfo.value) == (
        f"module {module_name!r} has no attribute {alias!r}"
    ), "the error must use the standard module attribute message"


@pytest.mark.parametrize("module_name", MODULE_NAMES, ids=MODULE_IDS)
@pytest.mark.parametrize("alias", REMOVED_ALIASES)
def test_removed_alias_named_import_fails(module_name: str, alias: str) -> None:
    """A named import of a removed alias raises ImportError."""
    namespace: dict[str, object] = {}
    with pytest.raises(ImportError, match=alias):
        exec(  # ruff: ignore[exec-builtin] - named import under test
            f"from {module_name} import {alias}",
            namespace,
        )

    assert alias not in namespace, f"{alias} must not be bound"


def test_star_import_binds_no_removed_aliases() -> None:
    """A star import binds only public exports, never the removed aliases."""
    namespace: dict[str, object] = {}
    exec(  # ruff: ignore[exec-builtin] - star import under test
        "from cmd_mox import *",
        namespace,
    )

    for alias in REMOVED_ALIASES:
        assert alias not in namespace, f"{alias} must not be bound by a star import"
    assert namespace["CommandDouble"] is CommandDouble, (
        "the star import must still bind CommandDouble"
    )


def test_test_doubles_has_no_attribute_fallback() -> None:
    """The implementation module no longer installs a removal shim."""
    assert "__getattr__" not in vars(test_doubles), (
        "test_doubles must not resolve removed names through __getattr__"
    )


def test_unknown_attribute_raises_attribute_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-alias unknown package attribute still raises AttributeError."""
    monkeypatch.delitem(vars(cmd_mox), "record", raising=False)
    missing = "not_a_double_alias"

    with pytest.raises(AttributeError, match="has no attribute") as excinfo:
        getattr(cmd_mox, missing)

    assert str(excinfo.value) == (f"module 'cmd_mox' has no attribute {missing!r}"), (
        "the error must use the standard module attribute message"
    )


def test_lazy_submodule_access_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-alias name still resolves its submodule."""
    monkeypatch.delitem(vars(cmd_mox), "record", raising=False)

    module = cmd_mox.record

    assert module is importlib.import_module("cmd_mox.record"), (
        "lazy submodule access must keep returning the module"
    )
