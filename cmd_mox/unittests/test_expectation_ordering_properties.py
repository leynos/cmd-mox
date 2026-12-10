"""Property tests for the expectation-ordering contract.

The oracle is independent of the verifier: it expands the ordered doubles in
creation order, repeats each by its configured count, and ignores calls to
unordered doubles. Verification must pass exactly when the filtered call
sequence equals that expansion. Toggles are generated across already-created
doubles, including earlier doubles after later ones are ordered, so a toggle
that moved a double would fail the property.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from cmd_mox.controller import CmdMox
from cmd_mox.errors import VerificationError
from cmd_mox.ipc import Invocation

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc

    from cmd_mox.expectations import Expectation
    from cmd_mox.test_doubles import CommandDouble


@dc.dataclass(frozen=True, slots=True)
class DoubleSpec:
    """One generated double configuration."""

    initial_ordered: bool
    count: int
    via_double: bool


_DOUBLE_SPECS = st.builds(
    DoubleSpec,
    initial_ordered=st.booleans(),
    count=st.integers(min_value=0, max_value=3),
    via_double=st.booleans(),
)

_DOUBLE_LISTS = st.lists(_DOUBLE_SPECS, min_size=1, max_size=4)


def _toggle(owner: CommandDouble | Expectation, *, ordered: bool) -> None:
    """Set *owner*'s ordering flag through its fluent method."""
    if ordered:
        owner.in_order()
    else:
        owner.any_order()


def _owner(double: CommandDouble, spec: DoubleSpec) -> CommandDouble | Expectation:
    """Return the API object that *spec* selects for *double*."""
    return double if spec.via_double else double.expectation


def _expected_sequence(
    specs: cabc.Sequence[DoubleSpec],
    ordered_flags: cabc.Sequence[bool],
) -> list[str]:
    """Expand ordered doubles into their creation-order call sequence."""
    expected: list[str] = []
    for index, (spec, ordered) in enumerate(zip(specs, ordered_flags, strict=True)):
        if ordered:
            expected.extend([f"cmd{index}"] * spec.count)
    return expected


def _relevant_commands(expected: list[str]) -> set[str]:
    """Return the commands that appear in the ordered expansion.

    A zero-count ordered expectation contributes no slots, so its calls are
    not part of the ordered sequence and are ignored by the order check.

    Returns
    -------
    set[str]
        The command names present in the expanded ordered sequence.
    """
    return set(expected)


def _build_controller(
    specs: cabc.Sequence[DoubleSpec],
    toggles: cabc.Sequence[tuple[int, bool]],
) -> CmdMox:
    """Create the doubles, apply initial flags, then apply global toggles."""
    mox = CmdMox()
    doubles: list[CommandDouble] = []
    for index, spec in enumerate(specs):
        double = mox.stub(f"cmd{index}").returns()
        double.times(spec.count)
        _toggle(_owner(double, spec), ordered=spec.initial_ordered)
        doubles.append(double)
    for index, ordered in toggles:
        _toggle(_owner(doubles[index], specs[index]), ordered=ordered)
    return mox


def _dispatch_sequence(mox: CmdMox, sequence: cabc.Sequence[str]) -> None:
    """Dispatch each command in *sequence* through *mox*."""
    for name in sequence:
        mox._handle_invocation(Invocation(command=name, args=[], stdin="", env={}))


def _assert_verification_result(
    mox: CmdMox,
    expected: list[str],
    sequence: cabc.Sequence[str],
) -> None:
    """Assert verification accepts exactly the expected ordered calls."""
    relevant = _relevant_commands(expected)
    observed = [name for name in sequence if name in relevant]
    if observed == expected:
        mox._run_verifiers()
    else:
        with pytest.raises(VerificationError):
            mox._run_verifiers()


@given(specs=_DOUBLE_LISTS, data=st.data())
@settings(deadline=None, max_examples=60)
def test_ordered_verification_matches_the_creation_order_expansion(
    specs: list[DoubleSpec], data: st.DataObject
) -> None:
    """Verification passes exactly when ordered calls match the expansion."""
    toggles = data.draw(
        st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=len(specs) - 1),
                st.booleans(),
            ),
            max_size=8,
        )
    )
    ordered_flags = [spec.initial_ordered for spec in specs]
    for index, ordered in toggles:
        ordered_flags[index] = ordered

    expected = _expected_sequence(specs, ordered_flags)
    names = [f"cmd{index}" for index in range(len(specs))]
    sequence = data.draw(
        st.one_of(
            st.just(expected),
            st.lists(st.sampled_from(names), max_size=8),
        )
    )

    mox = _build_controller(specs, toggles)
    _dispatch_sequence(mox, sequence)
    _assert_verification_result(mox, expected, sequence)
