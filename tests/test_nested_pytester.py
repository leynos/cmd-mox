"""Guard the nested pytester runner's access to the checkout's test helpers."""

from __future__ import annotations

import typing as typ

import pytest

pytest_plugins = ("pytester",)

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc

    from _pytest.pytester import RunResult

# A generated suite that imports from the checkout's ``tests`` package, as the
# plugin's parallel scenarios do. The installed distribution ships only
# ``cmd_mox``, so this import resolves only when the runner names the checkout.
_SUITE_IMPORTING_TEST_HELPERS = """
from tests.helpers.pytest_plugin import read_parallel_records


def test_checkout_helpers_are_importable():
    assert callable(read_parallel_records)
"""


@pytest.mark.parametrize(
    "worker_args",
    [
        pytest.param((), id="in-process"),
        pytest.param(("-n", "2", "-p", "xdist"), id="xdist-workers"),
    ],
)
def test_nested_suites_can_import_checkout_test_helpers(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
    worker_args: tuple[str, ...],
) -> None:
    """Nested suites, xdist workers included, resolve the ``tests`` package."""
    if worker_args:
        pytest.importorskip("xdist")
    pytester.makepyfile(test_imports_helpers=_SUITE_IMPORTING_TEST_HELPERS)

    result = run_nested_pytester(*worker_args)

    result.assert_outcomes(passed=1)
