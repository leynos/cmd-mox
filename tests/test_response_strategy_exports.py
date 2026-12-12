"""Tests that the response-strategy adapter no longer re-exports policy names."""

from __future__ import annotations

import importlib

import pytest

REMOVED_POLICY_NAMES = (
    "ResponseStrategy",
    "apply_expectation_env",
    "select_response_strategy",
)
POLICY_MODULE = "cmd_mox.response_strategy"
POLICY_IDS = ("response-strategy", "apply-expectation-env", "select-strategy")


@pytest.mark.parametrize("name", REMOVED_POLICY_NAMES, ids=POLICY_IDS)
def test_policy_reexport_attribute_is_absent(name: str) -> None:
    """The adapter no longer defines the policy names."""
    module = importlib.import_module(POLICY_MODULE)

    with pytest.raises(AttributeError, match=name) as excinfo:
        getattr(module, name)

    assert str(excinfo.value) == (
        f"module {POLICY_MODULE!r} has no attribute {name!r}"
    ), "the error must use the standard module attribute message"


@pytest.mark.parametrize("name", REMOVED_POLICY_NAMES, ids=POLICY_IDS)
def test_policy_reexport_named_import_fails(name: str) -> None:
    """A named import from the adapter raises ImportError."""
    namespace: dict[str, object] = {}
    with pytest.raises(ImportError, match=name):
        exec(  # ruff: ignore[exec-builtin] - named import under test
            f"from {POLICY_MODULE} import {name}",
            namespace,
        )

    assert name not in namespace, f"{name} must not be bound"


def test_policy_reexports_are_not_exported() -> None:
    """The adapter's ``__all__`` no longer lists the policy names."""
    module = importlib.import_module(POLICY_MODULE)
    exported = module.__all__

    assert set(REMOVED_POLICY_NAMES).isdisjoint(exported), (
        "the policy names must not be adapter exports"
    )
