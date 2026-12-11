"""Registration tests for the ``cmd_mox`` pytest plugin.

These drive a nested pytest with the plugin loaded through ``-p`` so the
start-up hooks (``pytest_addoption`` and ``pytest_configure``) run during the
test. The outer session loads the plugin at import time, which is too early to
observe a mutated hook, so a nested run is the only seam that exercises them.

The tests deliberately avoid the ``cmd_mox`` fixture, so they need no Unix
sockets and run on every supported platform.
"""

from __future__ import annotations

import dataclasses as dc
import textwrap
import typing as typ

import pytest

pytest_plugins = ("pytester",)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from _pytest.pytester import RunResult

_PLUGIN = "cmd_mox.pytest_plugin"

#: Sentences that must appear in ``pytest --help`` after the plugin's options
#: and ini entries are registered. Whitespace is normalised before matching.
_HELP_SENTENCES: typ.Final[tuple[str, ...]] = (
    "cmd_mox: --cmd-mox-auto-lifecycle",
    (
        "Enable automatic replay() before yielding the cmd_mox fixture and "
        "verify() during teardown. Overrides the pytest.ini setting."
    ),
    "--no-cmd-mox-auto-lifecycle",
    (
        "Disable automatic replay()/verify() around the cmd_mox fixture. "
        "Overrides the pytest.ini setting."
    ),
    "--cmd-mox-fail-fast",
    (
        "Answer a mock call that cannot match its expectation with a failure "
        "response. Overrides the pytest.ini setting."
    ),
    "--no-cmd-mox-fail-fast",
    (
        "Answer mock calls normally even when they cannot match, deferring "
        "the failure to verify(). Overrides the pytest.ini setting."
    ),
    "cmd_mox_auto_lifecycle (bool):",
    (
        "Automatically call replay() before yielding the cmd_mox fixture and "
        "verify() during teardown."
    ),
    "cmd_mox_fail_fast (bool):",
    (
        "Answer a mock call that cannot match its expectation with a failure "
        "response instead of deferring the failure to verify()."
    ),
)

#: The marker help pytest prints once ``pytest_configure`` registers it.
_MARKER_DESCRIPTION: typ.Final[str] = (
    "@pytest.mark.cmd_mox(auto_lifecycle: bool, fail_fast: bool): "
    "override automatic replay()/verify() behaviour or fail-fast mock "
    "mismatch handling for a single test. Omitted arguments inherit the "
    "command-line or ini setting."
)

#: A generated test that reports the registered option and ini values.
_OPTION_PROBE = """
def test_registered_options(pytestconfig):
    config = pytestconfig
    assert config.getoption("cmd_mox_auto_lifecycle") is {auto_option!r}
    assert config.getoption("cmd_mox_fail_fast") is {fail_fast_option!r}
    assert config.getini("cmd_mox_auto_lifecycle") is {auto_ini!r}
    assert config.getini("cmd_mox_fail_fast") is {fail_fast_ini!r}
"""


def _normalized(text: str) -> str:
    """Collapse whitespace so wrapped help output can be matched exactly."""
    return " ".join(text.split())


@dc.dataclass(slots=True, frozen=True)
class _OptionRegistrationCase:
    """One row of the option-registration truth table."""

    cli_args: tuple[str, ...] = ()
    ini_lines: tuple[str, ...] = ()
    auto_option: bool | None = None
    fail_fast_option: bool | None = None
    auto_ini: bool = True
    fail_fast_ini: bool = False


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_OptionRegistrationCase(), id="defaults"),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=("--cmd-mox-auto-lifecycle",),
                auto_option=True,
            ),
            id="auto-enabled",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=("--no-cmd-mox-auto-lifecycle",),
                auto_option=False,
            ),
            id="auto-disabled",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=("--cmd-mox-fail-fast",),
                fail_fast_option=True,
            ),
            id="fail-fast-enabled",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=("--no-cmd-mox-fail-fast",),
                fail_fast_option=False,
            ),
            id="fail-fast-disabled",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=(
                    "--cmd-mox-auto-lifecycle",
                    "--no-cmd-mox-auto-lifecycle",
                ),
                auto_option=False,
            ),
            id="auto-flags-last-wins",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=(
                    "--cmd-mox-fail-fast",
                    "--no-cmd-mox-fail-fast",
                ),
                fail_fast_option=False,
            ),
            id="fail-fast-flags-last-wins",
        ),
        pytest.param(
            _OptionRegistrationCase(
                ini_lines=(
                    "cmd_mox_auto_lifecycle = false",
                    "cmd_mox_fail_fast = true",
                ),
                auto_ini=False,
                fail_fast_ini=True,
            ),
            id="ini-overrides-defaults",
        ),
        pytest.param(
            _OptionRegistrationCase(
                cli_args=("--cmd-mox-auto-lifecycle",),
                ini_lines=("cmd_mox_auto_lifecycle = false",),
                auto_option=True,
                auto_ini=False,
            ),
            id="cli-does-not-change-ini",
        ),
    ],
)
def test_options_and_ini_values_are_registered(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
    case: _OptionRegistrationCase,
) -> None:
    """Registered options parse and ini entries keep their declared types."""
    if case.ini_lines:
        pytester.makeini(
            "[pytest]\n" + "\n".join(case.ini_lines) + "\n",
        )
    test_file = pytester.makepyfile(
        test_options=_OPTION_PROBE.format(
            auto_option=case.auto_option,
            fail_fast_option=case.fail_fast_option,
            auto_ini=case.auto_ini,
            fail_fast_ini=case.fail_fast_ini,
        )
    )

    result = run_nested_pytester(
        *case.cli_args,
        "-p",
        _PLUGIN,
        test_path=test_file,
    )

    result.assert_outcomes(passed=1)


def test_help_lists_plugin_options_and_ini_entries(
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """``--help`` names every option and describes each one exactly."""
    monkeypatch.setenv("COLUMNS", "200")

    result = run_nested_pytester("--help", "-p", _PLUGIN)

    assert result.ret == pytest.ExitCode.OK, result.stdout.str()
    output = _normalized(result.stdout.str())
    missing = [sentence for sentence in _HELP_SENTENCES if sentence not in output]
    assert not missing, f"missing help text: {missing}\n{output}"


def test_markers_lists_the_cmd_mox_marker_description(
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """``--markers`` prints the registered marker line verbatim."""
    monkeypatch.setenv("COLUMNS", "200")

    result = run_nested_pytester("--markers", "-p", _PLUGIN)

    assert result.ret == pytest.ExitCode.OK, result.stdout.str()
    assert _MARKER_DESCRIPTION in _normalized(result.stdout.str()), (
        "the marker description must be registered verbatim"
    )


def test_marker_is_accepted_under_strict_markers(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """The marker is registered even when the fixture is never requested."""
    test_file = pytester.makepyfile(
        test_marked=textwrap.dedent(
            """
            import pytest

            @pytest.mark.cmd_mox(auto_lifecycle=False)
            def test_marked_without_requesting_the_fixture():
                assert True
            """
        )
    )

    result = run_nested_pytester(
        "--strict-markers",
        "-p",
        _PLUGIN,
        test_path=test_file,
    )

    result.assert_outcomes(passed=1)
