"""Property tests for the expectation-ordering contract.

The oracle is independent of the verifier: it expands the ordered doubles in
creation order, repeats each by its configured count, and ignores calls to
unordered doubles. Verification must pass exactly when the filtered call
sequence equals that expansion. Because the expansion is built in creation
order, a toggle that moved a double would fail the property.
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
    toggles: tuple[bool, ...]
    count: int
    via_double: bool

    @property
    def final_ordered(self) -> bool:
        """Whether the expectation is ordered after every toggle."""
        return self.toggles[-1] if self.toggles else self.initial_ordered


_DOUBLE_SPECS = st.builds(
    DoubleSpec,
    initial_ordered=st.booleans(),
    toggles=st.lists(st.booleans(), max_size=4).map(tuple),
    count=st.integers(min_value=0, max_value=3),
    via_double=st.booleans(),
)

_CONFIGS = st.lists(_DOUBLE_SPECS, min_size=1, max_size=4)


def _toggle(owner: CommandDouble | Expectation, *, ordered: bool) -> None:
    """Set *owner*'s ordering flag through its fluent method."""
    if ordered:
        owner.in_order()
    else:
        owner.any_order()


def _apply_order(double: CommandDouble, spec: DoubleSpec) -> None:
    """Apply *spec*'s initial flag and toggle sequence to *double*."""
    owner = double if spec.via_double else double.expectation
    _toggle(owner, ordered=spec.initial_ordered)
    for ordered in spec.toggles:
        _toggle(owner, ordered=ordered)


def _expected_sequence(specs: cabc.Sequence[DoubleSpec]) -> list[str]:
    """Expand ordered doubles into their creation-order call sequence."""
    expected: list[str] = []
    for index, spec in enumerate(specs):
        if spec.final_ordered:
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


@given(specs=_CONFIGS, data=st.data())
@settings(deadline=None, max_examples=60)
def test_ordered_verification_matches_the_creation_order_expansion(
    specs: list[DoubleSpec], data: st.DataObject
) -> None:
    """Verification passes exactly when ordered calls match the expansion."""
    expected = _expected_sequence(specs)
    relevant_commands = _relevant_commands(expected)
    names = [f"cmd{index}" for index in range(len(specs))]
    sequence = data.draw(
        st.one_of(
            st.just(expected),
            st.lists(st.sampled_from(names), max_size=8),
        )
    )

    mox = CmdMox()
    for index, spec in enumerate(specs):
        double = mox.stub(f"cmd{index}").returns()
        double.times(spec.count)
        _apply_order(double, spec)

    for name in sequence:
        mox._handle_invocation(Invocation(command=name, args=[], stdin="", env={}))

    observed = [name for name in sequence if name in relevant_commands]
    if observed == expected:
        mox._run_verifiers()
    else:
        with pytest.raises(VerificationError):
            mox._run_verifiers()
