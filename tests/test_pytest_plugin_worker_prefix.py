"""Worker-prefix and sanitisation tests for the internal plugin manager.

The tests verify that ``_build_worker_prefix()`` selects the xdist worker id
from the environment or ``workerinput``, sanitises it to filesystem-safe
characters, and incorporates the process id. Managers come from the shared
``make_manager`` fixture and the stubs in
``tests/helpers/pytest_plugin_stubs.py``; a Hypothesis property checks the
sanitiser over arbitrary Unicode text.
"""

from __future__ import annotations

import dataclasses as dc
import os
import string
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cmd_mox import pytest_plugin
from cmd_mox.environment import EnvironmentManager
from tests.helpers.pytest_plugin_stubs import StubConfig, StubRequest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox.pytest_plugin import _CmdMoxManager


@dc.dataclass(slots=True, frozen=True)
class _WorkerInput:
    """Stand-in for pytest-xdist's ``workerinput`` namespace object."""

    workerid: object


@dc.dataclass(slots=True, frozen=True)
class _WorkerPrefixCase:
    """Input and expected result for worker-prefix generation."""

    env_var: str | None
    workerinput: object
    expected_worker: str


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput={"workerid": "gw-dict"},
                expected_worker="gw-dict",
            ),
            id="mapping-workerinput",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="env-worker",
                workerinput={"workerid": "gw-dict"},
                expected_worker="env-worker",
            ),
            id="env-override",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="",
                workerinput={"workerid": "gw-dict"},
                expected_worker="",
            ),
            id="empty-env-var",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput={},
                expected_worker="main",
            ),
            id="mapping-without-workerid",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput={"workerid": None},
                expected_worker="main",
            ),
            id="mapping-workerid-none",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput={"workerid": 42},
                expected_worker="42",
            ),
            id="mapping-workerid-non-string",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput=_WorkerInput(workerid="gw-attr"),
                expected_worker="gw-attr",
            ),
            id="object-workerinput",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput=object(),
                expected_worker="main",
            ),
            id="unexpected-workerinput",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var=None,
                workerinput=None,
                expected_worker="main",
            ),
            id="absent-workerinput",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="env worker*!",
                workerinput=None,
                expected_worker="env-worker-",
            ),
            id="sanitised-worker",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="a  b**c",
                workerinput=None,
                expected_worker="a-b-c",
            ),
            id="collapsed-runs",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="wörker",
                workerinput=None,
                expected_worker="w-rker",
            ),
            id="unicode-replacement",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="a_b.c-d",
                workerinput=None,
                expected_worker="a_b.c-d",
            ),
            id="safe-characters-preserved",
        ),
        pytest.param(
            _WorkerPrefixCase(
                env_var="*a*",
                workerinput=None,
                expected_worker="-a-",
            ),
            id="leading-and-trailing-replacement",
        ),
    ],
)
def test_worker_prefix_generation(
    monkeypatch: pytest.MonkeyPatch,
    make_manager: cabc.Callable[..., _CmdMoxManager],
    case: _WorkerPrefixCase,
) -> None:
    """Ensure the worker prefix is exactly ``cmdmox-<worker>-<pid>-``."""
    if case.env_var is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", case.env_var)

    config = StubConfig(workerinput=case.workerinput)
    request = StubRequest(config=config)

    manager = make_manager(request)

    env = manager.mox.environment
    assert isinstance(env, EnvironmentManager), (
        "the manager must expose an EnvironmentManager"
    )
    expected = f"cmdmox-{case.expected_worker}-{os.getpid()}-"
    assert env._prefix == expected, f"expected {expected!r}, got {env._prefix!r}"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("worker", "worker", id="plain"),
        pytest.param("a  b**c", "a-b-c", id="collapsed-runs"),
        pytest.param("wörker", "w-rker", id="unicode"),
        pytest.param("a_b.c-d", "a_b.c-d", id="preserved"),
        pytest.param("GW0", "GW0", id="uppercase"),
        pytest.param("*a*", "-a-", id="edges"),
        pytest.param("", "", id="empty"),
    ],
)
def test_sanitize_worker_id_collapses_disallowed_runs(
    value: str, expected: str
) -> None:
    """Sanitisation replaces each disallowed run with one dash."""
    assert pytest_plugin._sanitize_worker_id(value) == expected, (
        "sanitisation must preserve only filesystem-safe characters"
    )


_ALLOWED_WORKER_CHARS: typ.Final[frozenset[str]] = frozenset(
    string.ascii_letters + string.digits + "_.-"
)


@given(st.text())
def test_sanitize_worker_id_is_safe_and_idempotent(value: str) -> None:
    """Sanitised identifiers use only safe characters and stabilise."""
    sanitized = pytest_plugin._sanitize_worker_id(value)

    assert set(sanitized) <= _ALLOWED_WORKER_CHARS, (
        "sanitisation must leave only filesystem-safe characters"
    )
    assert pytest_plugin._sanitize_worker_id(sanitized) == sanitized, (
        "sanitising an already sanitised identifier must be a no-op"
    )
