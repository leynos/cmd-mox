"""Unit tests for the lazy package export helpers."""

from __future__ import annotations

import builtins
import importlib
import sys
import typing as typ

import pytest

import cmd_mox
from cmd_mox._lazy_exports import load_cmd_mox_fixture

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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
    real_import = builtins.__import__

    def blocked_import(
        name: str,
        globals_: cabc.Mapping[str, object] | None = None,
        locals_: cabc.Mapping[str, object] | None = None,
        fromlist: cabc.Sequence[str] | None = (),
        level: int = 0,
    ) -> object:
        """Reject the pytest import so the loader takes its error path."""
        if name == "pytest":
            msg = "No module named 'pytest'"
            raise ModuleNotFoundError(msg, name="pytest")
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.delitem(sys.modules, "cmd_mox.pytest_plugin", raising=False)
    monkeypatch.setattr(builtins, "__import__", blocked_import)

    with pytest.raises(RuntimeError, match="requires pytest") as excinfo:
        load_cmd_mox_fixture()

    assert isinstance(excinfo.value.__cause__, ModuleNotFoundError), (
        "the RuntimeError must preserve the import failure as its cause"
    )


def test_package_getattr_caches_the_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attribute access returns and caches the same fixture callable."""
    monkeypatch.delitem(vars(cmd_mox), "cmd_mox_fixture", raising=False)

    fixture = cmd_mox.cmd_mox_fixture

    assert fixture is load_cmd_mox_fixture(), (
        "the attribute must resolve to the plugin fixture"
    )
    assert vars(cmd_mox)["cmd_mox_fixture"] is fixture, (
        "the fixture must be cached in the package namespace"
    )
