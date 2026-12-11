"""Unit and property tests for the lazy package export helpers."""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import pkgutil
import sys
import typing as typ

import hypothesis
import hypothesis.strategies as st
import pytest

import cmd_mox
from cmd_mox._lazy_exports import load_cmd_mox_fixture

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_ABSENT = object()
_SUBMODULE_NAMES = tuple(
    sorted(info.name for info in pkgutil.iter_modules(cmd_mox.__path__))
)
_RESERVED_NAMES = (
    frozenset(vars(cmd_mox)) | frozenset(cmd_mox.__all__) | frozenset(_SUBMODULE_NAMES)
)


class _MissingPytestFinder(importlib.abc.MetaPathFinder):
    """Meta-path finder that reports pytest as unavailable."""

    def find_spec(
        self,
        fullname: str,
        path: cabc.Sequence[str] | None = None,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        """Raise for pytest and defer every other module to later finders."""
        if fullname == "pytest":
            msg = "No module named 'pytest'"
            raise ModuleNotFoundError(msg, name="pytest")


def _block_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a fresh pytest import fail as if pytest were not installed."""
    monkeypatch.delitem(sys.modules, "cmd_mox.pytest_plugin", raising=False)
    monkeypatch.delitem(sys.modules, "pytest", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_MissingPytestFinder(), *sys.meta_path])


def _restore_module_attribute(request: pytest.FixtureRequest, name: str) -> None:
    """Remove *name* now and restore its original state at teardown."""
    original = vars(cmd_mox).get(name, _ABSENT)

    def restore() -> None:
        """Restore the original attribute, or remove a newly cached one."""
        if original is _ABSENT:
            vars(cmd_mox).pop(name, None)
        else:
            vars(cmd_mox)[name] = original

    request.addfinalizer(restore)
    vars(cmd_mox).pop(name, None)


def test_load_cmd_mox_fixture_returns_the_plugin_fixture() -> None:
    """The helper returns the pytest fixture callable."""
    plugin = importlib.import_module("cmd_mox.pytest_plugin")

    assert load_cmd_mox_fixture() is plugin.cmd_mox, (
        "the helper must return the plugin's cmd_mox fixture"
    )


def test_load_cmd_mox_fixture_requires_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing pytest import becomes a RuntimeError with its cause."""
    _block_pytest(monkeypatch)

    with pytest.raises(RuntimeError, match="requires pytest") as excinfo:
        load_cmd_mox_fixture()

    assert isinstance(excinfo.value.__cause__, ModuleNotFoundError), (
        "the RuntimeError must preserve the import failure as its cause"
    )


def test_package_getattr_caches_the_fixture(
    request: pytest.FixtureRequest,
) -> None:
    """Attribute access returns and caches the same fixture callable."""
    _restore_module_attribute(request, "cmd_mox_fixture")

    fixture = cmd_mox.cmd_mox_fixture

    assert fixture is load_cmd_mox_fixture(), (
        "the attribute must resolve to the plugin fixture"
    )
    assert vars(cmd_mox)["cmd_mox_fixture"] is fixture, (
        "the fixture must be cached in the package namespace"
    )


@pytest.mark.parametrize("name", _SUBMODULE_NAMES)
def test_getattr_resolves_and_caches_every_submodule(
    request: pytest.FixtureRequest,
    name: str,
) -> None:
    """Every real submodule resolves through the hook and is cached."""
    _restore_module_attribute(request, name)

    module = getattr(cmd_mox, name)

    assert module is importlib.import_module(f"cmd_mox.{name}"), (
        "the attribute must be the imported submodule"
    )
    assert vars(cmd_mox)[name] is module, "the submodule must be cached"


@hypothesis.settings(max_examples=50, deadline=None)
@hypothesis.given(
    name=st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,30}", fullmatch=True).filter(
        lambda candidate: (
            candidate not in _RESERVED_NAMES
            and f"cmd_mox.{candidate}" not in sys.modules
        )
    )
)
def test_getattr_rejects_unknown_identifiers(name: str) -> None:
    """Unknown identifiers raise the standard module AttributeError."""
    with pytest.raises(AttributeError, match="has no attribute") as excinfo:
        getattr(cmd_mox, name)

    assert str(excinfo.value) == f"module 'cmd_mox' has no attribute {name!r}", (
        "the error must use the standard module attribute message"
    )


def test_missing_transitive_dependency_is_not_converted(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """A missing dependency inside a submodule propagates ModuleNotFoundError."""
    name = "pytest_plugin"
    _restore_module_attribute(request, name)
    _block_pytest(monkeypatch)

    with pytest.raises(ModuleNotFoundError, match="pytest"):
        getattr(cmd_mox, name)
