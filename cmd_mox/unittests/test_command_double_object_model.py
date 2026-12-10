"""Unit tests for the ``CommandDouble`` object model."""

from __future__ import annotations

import typing as typ
import weakref

import pytest

from cmd_mox.controller import CmdMox, CommandDouble
from cmd_mox.domain import Invocation
from cmd_mox.test_doubles import DoubleKind

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_DOUBLE_FACTORIES = [
    pytest.param(CmdMox.stub, id="stub"),
    pytest.param(CmdMox.mock, id="mock"),
    pytest.param(CmdMox.spy, id="spy"),
]

_SPY_ASSERTIONS = [
    pytest.param("assert_called", (), id="assert_called"),
    pytest.param("assert_not_called", (), id="assert_not_called"),
    pytest.param("assert_called_with", ("unused",), id="assert_called_with"),
]

_FLUENT_CALLS = [
    pytest.param(lambda double: double.with_args("alpha"), id="with_args"),
    pytest.param(
        lambda double: double.with_matching_args("beta"), id="with_matching_args"
    ),
    pytest.param(lambda double: double.with_stdin("payload"), id="with_stdin"),
    pytest.param(lambda double: double.with_env({"CMOX_TEST": "1"}), id="with_env"),
    pytest.param(lambda double: double.times(1), id="times"),
    pytest.param(lambda double: double.times_called(1), id="times_called"),
    pytest.param(lambda double: double.in_order(), id="in_order"),
    pytest.param(lambda double: double.any_order(), id="any_order"),
]

_SENTINEL = object()


def _create_double(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> CommandDouble:
    """Create a distinctly named double from an unentered controller."""
    return factory(CmdMox(), "object-model-cmd")


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
def test_unknown_attribute_is_absent(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> None:
    """Unknown attributes are absent rather than typing-only stubs."""
    double = _create_double(factory)
    assert not hasattr(double, "nonexistent")
    assert getattr(double, "nonexistent", _SENTINEL) is _SENTINEL


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
@pytest.mark.parametrize(
    "method_name",
    [
        pytest.param("assert_caled", id="misspelt"),
        pytest.param("assert_called_once", id="unimplemented-mock-idiom"),
    ],
)
def test_unknown_method_raises_attribute_error(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
    method_name: str,
) -> None:
    """Unknown assertion methods are ordinary attribute errors."""
    double = _create_double(factory)
    with pytest.raises(AttributeError, match=method_name):
        getattr(double, method_name)()


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
def test_undeclared_attribute_assignment_is_rejected(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> None:
    """Slots reject attributes the class does not declare."""
    double = _create_double(factory)
    attribute_name = "undeclared"
    with pytest.raises(AttributeError, match=attribute_name):
        setattr(double, attribute_name, "value")


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
def test_instances_have_no_dict(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> None:
    """Slots are effective because no base class supplies ``__dict__``."""
    double = _create_double(factory)
    assert not hasattr(double, "__dict__")


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
def test_instances_do_not_support_weak_references(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> None:
    """The slots omit ``__weakref__``, so weak references are rejected."""
    double = _create_double(factory)
    with pytest.raises(TypeError, match="weak reference"):
        weakref.ref(double)


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
def test_class_has_a_plain_mro(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
) -> None:
    """``CommandDouble`` derives directly from ``object``."""
    double = _create_double(factory)
    assert type(double).__mro__ == (CommandDouble, object)
    assert isinstance(double, CommandDouble)


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES)
@pytest.mark.parametrize("fluent_call", _FLUENT_CALLS)
def test_fluent_methods_return_the_same_double(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
    fluent_call: cabc.Callable[[CommandDouble], CommandDouble],
) -> None:
    """Every formerly protocol-declared method supports chaining."""
    double = _create_double(factory)
    assert fluent_call(double) is double


@pytest.mark.parametrize("factory", _DOUBLE_FACTORIES[:2])
@pytest.mark.parametrize(("method_name", "args"), _SPY_ASSERTIONS)
def test_spy_assertions_on_non_spies_raise_type_error(
    factory: cabc.Callable[[CmdMox, str], CommandDouble],
    method_name: str,
    args: tuple[str, ...],
) -> None:
    """Using a spy assertion on a stub or mock is a usage error."""
    double = _create_double(factory)
    assert double.kind is not DoubleKind.SPY
    with pytest.raises(
        TypeError,
        match=rf"^{method_name}\(\) is only valid for spies$",
    ):
        getattr(double, method_name)(*args)


def test_unmet_spy_expectation_remains_an_assertion_error() -> None:
    """A genuine spy failure keeps raising ``AssertionError``."""
    spy = CmdMox().spy("object-model-cmd")
    with pytest.raises(AssertionError, match="never called"):
        spy.assert_called()


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        pytest.param(lambda stdin: 1, True, id="truthy-non-boolean"),
        pytest.param(lambda stdin: "", False, id="falsy-non-boolean"),
    ],
)
def test_with_stdin_accepts_object_returning_predicates(
    predicate: cabc.Callable[[str], object],
    *,
    expected: bool,
) -> None:
    """Hand-picked truthy and falsy objects are coerced with ``bool``."""
    double = CmdMox().spy("object-model-cmd").with_stdin(predicate)
    invocation = Invocation(
        command="object-model-cmd",
        args=[],
        stdin="payload",
        env={},
    )
    assert double.matches(invocation) is expected
