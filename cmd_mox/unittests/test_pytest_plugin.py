"""End-to-end tests for the pytest plugin in the shipped test tree.

The tests run the plugin through nested pytester invocations: fixture
lifecycle, worker-prefix shims, verification outcomes, and the auto-lifecycle
and fail-fast precedence matrices. They complement the focused modules under
``tests/test_pytest_plugin_*.py``: this module exercises the plugin as an
installed user would, while those isolate registration, manager, prefix, and
teardown behaviour.
"""

from __future__ import annotations

import dataclasses as dc
import json
import textwrap
import typing as typ
from pathlib import Path

import pytest

import cmd_mox as cmd_mox_package
from cmd_mox.controller import Phase
from cmd_mox.unittests import pytest_plugin_module_utils as plugin_utils
from cmd_mox.unittests.pytest_plugin_module_utils import LifecyclePhase
from cmd_mox.unittests.test_invocation_journal import _shim_cmd_path
from tests.helpers.pytest_plugin import load_parallel_suite, read_parallel_records

# pylint: disable-next=reexport-by-assignment  # pytest marker hook
pytestmark = pytest.mark.requires_unix_sockets

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    import collections.abc as cabc
    import subprocess

    from _pytest.pytester import RunResult

    from cmd_mox.controller import CmdMox


@dc.dataclass(slots=True, frozen=True)
class AutoLifecycleTestCase:
    """Test case data for auto-lifecycle configuration scenarios."""

    config_method: str
    ini_setting: str | None
    cli_args: tuple[str, ...]
    test_decorator: str
    expected_phase: LifecyclePhase
    expect_auto_fail: bool = False


@dc.dataclass(slots=True, frozen=True)
class BodyExceptionTestCase:
    """Test case data for call-stage exception scenarios."""

    exception_type: type[BaseException]
    message: str
    expected_exit: pytest.ExitCode


@dc.dataclass(slots=True, frozen=True)
class WorkerPrefixTestCase:
    """Test case data for worker-specific shim prefixes."""

    worker_id: str | None
    expected_fragment: str


@dc.dataclass(slots=True, frozen=True)
class VerificationTestCase:
    """Test module and expected outcomes for verification behavior."""

    test_definition: str
    expected_outcomes: dict[str, int]
    expected_output: str


pytest_plugins = ("cmd_mox.pytest_plugin", "pytester")

# Flags that disable CI-injected plugins (e.g. slipcover) which can fail
# when re-loaded inside pytester subprocess runs.
_DISABLE_CI_PLUGINS = ("-p", "no:slipcover")


def test_fixture_basic(
    cmd_mox: CmdMox,
    run: cabc.Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Fixture yields a CmdMox instance and cleans up."""
    cmd_mox.stub("hello").returns(stdout="hi")
    assert cmd_mox.phase is Phase.REPLAY, "the fixture must replay before yielding"
    cmd_path = _shim_cmd_path(cmd_mox, "hello")
    result = run([str(cmd_path)])
    assert result.stdout.strip() == "hi", "the shim must return the stubbed output"


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(WorkerPrefixTestCase("gw99", "gw99"), id="xdist-worker"),
        pytest.param(WorkerPrefixTestCase(None, "main"), id="main-process"),
    ],
)
def test_worker_prefixes(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
    test_case: WorkerPrefixTestCase,
) -> None:
    """Worker ID is reflected in the environment prefix; falls back to 'main'."""
    _run_prefix_scenario(pytester, monkeypatch, run_nested_pytester, test_case)


def _run_prefix_scenario(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
    test_case: WorkerPrefixTestCase,
) -> None:
    """Execute a minimal test module and assert the shim prefix fragment."""
    if test_case.worker_id is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", test_case.worker_id)

    test_module = textwrap.dedent(
        f"""
        import os
        from pathlib import Path
        from cmd_mox.unittests.conftest import run_subprocess

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        def _shim_cmd_path(mox, name):
            sd = mox.environment.shim_dir
            assert sd is not None
            return Path(sd) / name

        def test_prefix(cmd_mox):
            cmd_mox.stub('foo').returns(stdout='bar')
            res = run_subprocess([str(_shim_cmd_path(cmd_mox, 'foo'))])
            assert res.stdout.strip() == 'bar'
            shim_base = Path(cmd_mox.environment.shim_dir).name
            expected = f'cmdmox-{test_case.expected_fragment}-{{os.getpid()}}-'
            assert shim_base.startswith(expected), (shim_base, expected)
        """
    )
    pytester.makepyfile(test_module)
    result = run_nested_pytester("-s", *_DISABLE_CI_PLUGINS)
    result.assert_outcomes(passed=1)


def test_parallel_workers_use_isolated_directories(
    pytester: pytest.Pytester,
    parallel_artifact_dir: Path,
    request: pytest.FixtureRequest,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Parallel workers should each receive isolated shim directories and sockets."""
    pytest.importorskip("xdist")

    pytester.makepyfile(load_parallel_suite())
    result = run_nested_pytester("-n2", "-s", *_DISABLE_CI_PLUGINS)
    result.assert_outcomes(passed=2)

    records = read_parallel_records(parallel_artifact_dir)
    assert len(records) == 2, "both workers must record one result"
    assert {record.label for record in records} == {"alpha", "beta"}, (
        "each worker must record its own label"
    )

    shim_dirs = {record.shim_dir for record in records}
    sockets = {record.socket for record in records}
    workers = {record.worker for record in records}

    assert len(shim_dirs) == len(records), "shim directories must be per-worker"
    assert len(sockets) == len(records), "sockets must be per-worker"
    assert len(workers) == len(records), "worker identities must be distinct"

    for record in records:
        assert record.cwd == Path(request.config.invocation_params.dir).resolve(), (
            "the worker's process cwd differs from the outer invocation directory"
        )
        assert record.package_origin == Path(cmd_mox_package.__file__).resolve(), (
            "the worker imported cmd_mox from a different package origin"
        )
        assert record.socket.parent == record.shim_dir, (
            "the socket must live beside the shims"
        )
        assert not record.shim_dir.exists(), "the shim directory must be removed"
        assert not record.socket.exists(), "the socket must be removed"


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(
            VerificationTestCase(
                test_definition="""
def test_missing_invocation(cmd_mox):
    cmd_mox.mock("hello").returns(stdout="hi")
""",
                expected_outcomes={"passed": 1, "errors": 1},
                expected_output="*UnfulfilledExpectationError*",
            ),
            id="missing-invocation-fails-during-teardown",
        ),
        pytest.param(
            VerificationTestCase(
                test_definition="""
def test_failure(cmd_mox):
    cmd_mox.mock("late").returns(stdout="ok")
    assert False
""",
                expected_outcomes={"failed": 1},
                expected_output="*assert False*",
            ),
            id="verification-error-suppressed-on-test-failure",
        ),
    ],
)
def test_verification_outcomes(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
    test_case: VerificationTestCase,
) -> None:
    """Check distinct verification outcomes through the same nested setup."""
    test_file = pytester.makepyfile(
        'pytest_plugins = ("cmd_mox.pytest_plugin",)\n\n'
        + textwrap.dedent(test_case.test_definition)
    )

    result = run_nested_pytester(
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
    )
    result.assert_outcomes(**test_case.expected_outcomes)
    result.stdout.fnmatch_lines([test_case.expected_output])


def _note_probe_conftest(teardown_artifact: Path) -> str:
    """Return the conftest recording call notes and teardown sections."""
    return textwrap.dedent(
        f"""
        import json
        from pathlib import Path

        import pytest

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        TEARDOWN_ARTIFACT = Path({str(teardown_artifact)!r})
        CALL_EXCEPTION = None

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(item, call):
            global CALL_EXCEPTION
            outcome = yield
            report = outcome.get_result()
            if report.when == "call" and call.excinfo is not None:
                CALL_EXCEPTION = call.excinfo.value

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_logreport(report):
            yield
            if report.when == "teardown" and CALL_EXCEPTION is not None:
                TEARDOWN_ARTIFACT.write_text(
                    json.dumps(
                        {{
                            "type": type(CALL_EXCEPTION).__name__,
                            "notes": list(
                                getattr(CALL_EXCEPTION, "__notes__", [])
                            ),
                            "sections": [
                                list(section) for section in report.sections
                            ],
                        }}
                    )
                )
        """
    )


def _note_probe_module() -> str:
    """Return the failing test module used by the note probe."""
    return textwrap.dedent(
        """
        def test_body_failure(cmd_mox):
            cmd_mox.mock("late").returns(stdout="ok")
            assert False, "body boom"
        """
    )


def _dynamic_note_probe_module() -> str:
    """Return a failing module that requests cmd_mox dynamically."""
    return textwrap.dedent(
        """
        def test_body_failure(request):
            mox = request.getfixturevalue("cmd_mox")
            mox.mock("late").returns(stdout="ok")
            assert False, "body boom"
        """
    )


def _assert_note_probe(teardown_artifact: Path, result: RunResult) -> None:
    """Assert the captured body exception carries the verification note."""
    result.assert_outcomes(failed=1)
    record = json.loads(teardown_artifact.read_text())
    assert record["type"] == "AssertionError"
    sections = dict(record["sections"])
    section_name = "Captured cmd_mox verification teardown"
    assert section_name in sections
    section_content = sections[section_name]
    verification_message = section_content.removeprefix("UnfulfilledExpectationError: ")
    assert record["notes"] == [
        f"cmd-mox verification also failed: {verification_message}"
    ]
    output = result.stdout.str()
    assert "UnfulfilledExpectationError" in output
    assert section_name in output


def test_verification_failure_note_surfaces_on_failing_body(
    pytester: pytest.Pytester,
    tmp_path: Path,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """A failing body keeps its exception and carries the verification note."""
    teardown_artifact = tmp_path / "teardown.json"
    pytester.makeconftest(_note_probe_conftest(teardown_artifact))
    test_file = pytester.makepyfile(_note_probe_module())

    result = run_nested_pytester(
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
    )

    _assert_note_probe(teardown_artifact, result)


def test_verification_failure_note_supports_dynamic_fixture_request(
    pytester: pytest.Pytester,
    tmp_path: Path,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """A dynamically requested fixture still annotates the body exception."""
    teardown_artifact = tmp_path / "teardown.json"
    pytester.makeconftest(_note_probe_conftest(teardown_artifact))
    test_file = pytester.makepyfile(_dynamic_note_probe_module())

    result = run_nested_pytester(
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
    )

    _assert_note_probe(teardown_artifact, result)


def test_subprocess_runner_preserves_custom_pytester_ini(
    pytester: pytest.Pytester,
    isolated_pytester_config_args: cabc.Callable[[Path], tuple[str, ...]],
) -> None:
    """Subprocess configuration must keep test-authored marker settings."""
    inner_ini = pytester.makeini(
        "[pytest]\nmarkers = inner_config: marker from test-authored ini\n"
    )
    pytester.makepyfile(
        test_configured_ini=textwrap.dedent(
            """
            import pytest

            @pytest.mark.inner_config
            def test_uses_existing_ini():
                assert True
            """
        )
    )

    result = pytester.runpytest_subprocess(
        *isolated_pytester_config_args(inner_ini),
        "-q",
        "--strict-markers",
        *_DISABLE_CI_PLUGINS,
        timeout=30,
    )

    result.assert_outcomes(passed=1)


def test_call_hook_does_not_warn_on_ordinary_test_failure(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    isolated_pytester_config_args: cabc.Callable[[Path], tuple[str, ...]],
) -> None:
    """Ordinary assertion failures must not escape hook-wrapper teardown."""
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    plugin_utils.write_mutmut_pytester_config(pytester.path)
    inner_ini = pytester.makeini("[pytest]\n")
    pytester.makeconftest('pytest_plugins = ("cmd_mox.pytest_plugin",)')
    pytester.makepyfile(
        test_failure=textwrap.dedent(
            """
            def test_assertion_failure():
                assert False, "ordinary test failure"
            """
        )
    )

    result = pytester.runpytest_subprocess(
        *isolated_pytester_config_args(inner_ini),
        "-q",
        "-s",
        *_DISABLE_CI_PLUGINS,
        timeout=30,
    )
    output = result.stdout.str() + result.stderr.str()

    assert result.ret == pytest.ExitCode.TESTS_FAILED, "Assertion failed"
    assert "AssertionError: ordinary test failure" in output, "Assertion failed"
    assert "PluggyTeardownRaisedWarning" not in output, "Assertion failed"


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(
            BodyExceptionTestCase(
                KeyboardInterrupt, "body interrupt", pytest.ExitCode.INTERRUPTED
            ),
            id="keyboard-interrupt",
        ),
        pytest.param(
            BodyExceptionTestCase(
                SystemExit, "worker exit", pytest.ExitCode.TESTS_FAILED
            ),
            id="system-exit",
        ),
    ],
)
def test_call_hook_preserves_body_exception_during_verification_failure(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    test_case: BodyExceptionTestCase,
    isolated_pytester_config_args: cabc.Callable[[Path], tuple[str, ...]],
) -> None:
    """Test-body interrupts and worker exits remain primary at teardown."""
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    plugin_utils.write_mutmut_pytester_config(pytester.path)
    inner_ini = pytester.makeini("[pytest]\n")
    exception_name = test_case.exception_type.__name__
    pytester.makeconftest(
        textwrap.dedent(
            """
            import pytest

            from cmd_mox.controller import CmdMox

            pytest_plugins = ("cmd_mox.pytest_plugin",)

            @pytest.fixture(autouse=True)
            def fail_verification(monkeypatch):
                def _fail(self):
                    raise RuntimeError("verify boom")

                monkeypatch.setattr(CmdMox, "verify", _fail)
            """
        )
    )
    pytester.makepyfile(
        test_interrupted=textwrap.dedent(
            f"""
            def test_body_exit_with_verify_failure(cmd_mox):
                raise {exception_name}("{test_case.message}")
            """
        )
    )

    result = pytester.runpytest_subprocess(
        *isolated_pytester_config_args(inner_ini),
        "-q",
        "-s",
        timeout=30,
    )
    output = result.stdout.str() + result.stderr.str()

    assert result.ret == test_case.expected_exit, "Assertion failed"
    assert f"{exception_name}: {test_case.message}" in output, "Assertion failed"
    assert "Failed: cmd_mox verification" not in output, "Assertion failed"
    assert "cmd_mox teardown failure" not in output, "Assertion failed"
    assert "PluggyTeardownRaisedWarning" not in output, "Assertion failed"


def test_teardown_error_reports_failure(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Cleanup errors should fail the test with a helpful message."""
    test_file = pytester.makepyfile(
        """
        import pytest
        from cmd_mox.controller import CmdMox

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        @pytest.fixture(autouse=True)
        def break_exit(monkeypatch):
            def _boom(self, exc_type, exc, tb):
                raise OSError("kaboom")

            monkeypatch.setattr(CmdMox, "__exit__", _boom)

        def test_cleanup_error(cmd_mox):
            cmd_mox.stub("late").returns(stdout="ok")
        """
    )

    result = run_nested_pytester(
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
    )
    result.assert_outcomes(passed=1, errors=1)
    # pytester inherits an outer xdist worker's temporary-root prefix.
    expected = (
        "*cmd_mox teardown failure for *"
        "test_teardown_error_reports_failure.py::test_cleanup_error: "
        "verification OSError: kaboom; cleanup for "
        "*test_teardown_error_reports_failure.py::test_cleanup_error OSError: kaboom*"
    )
    result.stdout.fnmatch_lines([expected])


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(
            AutoLifecycleTestCase(
                config_method="pure_default",
                ini_setting=None,
                cli_args=(),
                test_decorator="",
                expected_phase=LifecyclePhase.REPLAY,
                expect_auto_fail=False,
            ),
            id="pure-default",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="both_flags_last_wins",
                ini_setting=None,
                cli_args=(
                    "--cmd-mox-auto-lifecycle",
                    "--no-cmd-mox-auto-lifecycle",
                ),
                test_decorator="",
                expected_phase=LifecyclePhase.RECORD,
                expect_auto_fail=False,
            ),
            id="both-flags-last-wins",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="bare_marker_inherits_ini",
                ini_setting="cmd_mox_auto_lifecycle = false",
                cli_args=(),
                test_decorator="@pytest.mark.cmd_mox()",
                expected_phase=LifecyclePhase.RECORD,
                expect_auto_fail=False,
            ),
            id="bare-marker-inherits-ini",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="ini_disables",
                ini_setting="cmd_mox_auto_lifecycle = false",
                cli_args=(),
                test_decorator="",
                expected_phase=LifecyclePhase.RECORD,
                expect_auto_fail=False,
            ),
            id="ini-disables",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="cli_disables",
                ini_setting=None,
                cli_args=("--no-cmd-mox-auto-lifecycle",),
                test_decorator="",
                expected_phase=LifecyclePhase.RECORD,
                expect_auto_fail=False,
            ),
            id="cli-disables",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="marker_overrides_ini",
                ini_setting="cmd_mox_auto_lifecycle = false",
                cli_args=(),
                test_decorator="@pytest.mark.cmd_mox(auto_lifecycle=True)",
                expected_phase=LifecyclePhase.AUTO_FAIL,
                expect_auto_fail=True,
            ),
            id="marker-overrides-ini",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="marker_overrides_cli",
                ini_setting=None,
                cli_args=("--no-cmd-mox-auto-lifecycle",),
                test_decorator="@pytest.mark.cmd_mox(auto_lifecycle=True)",
                expected_phase=LifecyclePhase.REPLAY,
                expect_auto_fail=False,
            ),
            id="marker-overrides-cli",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="fixture_param_bool",
                ini_setting=None,
                cli_args=(),
                test_decorator=(
                    '@pytest.mark.parametrize("cmd_mox", [False], indirect=True)'
                ),
                expected_phase=LifecyclePhase.RECORD,
                expect_auto_fail=False,
            ),
            id="fixture-param-bool",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="fixture_param_dict",
                ini_setting="cmd_mox_auto_lifecycle = false",
                cli_args=(),
                test_decorator="\n".join([
                    "@pytest.mark.parametrize(",
                    '    "cmd_mox", [{"auto_lifecycle": True}], indirect=True',
                    ")",
                ]),
                expected_phase=LifecyclePhase.REPLAY,
                expect_auto_fail=False,
            ),
            id="fixture-param-dict",
        ),
        pytest.param(
            AutoLifecycleTestCase(
                config_method="cli_overrides_ini",
                ini_setting="cmd_mox_auto_lifecycle = false",
                cli_args=("--cmd-mox-auto-lifecycle",),
                test_decorator="",
                expected_phase=LifecyclePhase.REPLAY,
                expect_auto_fail=False,
            ),
            id="cli-overrides-ini",
        ),
    ],
)
def test_auto_lifecycle_configuration(
    pytester: pytest.Pytester,
    test_case: AutoLifecycleTestCase,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Exercise lifecycle precedence without duplicating module scaffolding."""
    if test_case.ini_setting:
        pytester.makeini(
            textwrap.dedent(
                f"""
                [pytest]
                {test_case.ini_setting}
                """
            )
        )

    module = plugin_utils.generate_lifecycle_test_module(
        test_case.test_decorator,
        test_case.expected_phase,
        expect_auto_fail=test_case.expect_auto_fail,
    )
    module = f"# scenario: {test_case.config_method}\n" + module
    test_file = pytester.makepyfile(**{f"test_{test_case.config_method}.py": module})

    plugins: tuple[str, ...] = ("cmd_mox.pytest_plugin",) if test_case.cli_args else ()
    result = run_nested_pytester(
        *test_case.cli_args,
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
        plugins=plugins,
    )

    if test_case.expect_auto_fail:
        result.assert_outcomes(passed=1, errors=1)
        result.stdout.fnmatch_lines(["*UnfulfilledExpectationError*"])
    else:
        result.assert_outcomes(passed=1)


def _fail_fast_test_module(expected_returncode: int) -> str:
    """Return a nested module observing one mismatched mock call."""
    expected_stdout = "" if expected_returncode else "clean"
    return textwrap.dedent(
        f"""
        import subprocess

        import pytest

        from cmd_mox.unittests._env_helpers import shim_path

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        def _shim(mox, name):
            return str(shim_path(mox.environment, name))

        def test_mismatch(cmd_mox):
            cmd_mox.mock("git").with_args("status").returns(stdout="clean")
            result = subprocess.run(
                [_shim(cmd_mox, "git"), "push"],
                capture_output=True,
                text=True,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            assert result.returncode == {expected_returncode}
            assert result.stdout.strip() == {expected_stdout!r}
            if {expected_returncode}:
                assert "No mock expectation matches: git push" in result.stderr
        """
    )


def _with_decorator(module: str, decorator: str) -> str:
    """Insert *decorator* above the generated test function."""
    if not decorator:
        return module
    return module.replace("def test_mismatch", f"{decorator}\ndef test_mismatch")


@dc.dataclass(slots=True, frozen=True)
class _FailFastCase:
    """One row of the fail-fast configuration matrix."""

    decorator: str
    ini_setting: str | None
    cli_args: tuple[str, ...]
    expected_returncode: int


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_FailFastCase("", None, (), 0), id="default-defers"),
        pytest.param(
            _FailFastCase("", "cmd_mox_fail_fast = true", (), 1), id="ini-enables"
        ),
        pytest.param(
            _FailFastCase("", "cmd_mox_fail_fast = false", ("--cmd-mox-fail-fast",), 1),
            id="cli-over-ini",
        ),
        pytest.param(
            _FailFastCase(
                "@pytest.mark.cmd_mox(fail_fast=True)",
                "cmd_mox_fail_fast = false",
                ("--no-cmd-mox-fail-fast",),
                1,
            ),
            id="marker-over-cli-and-ini",
        ),
        pytest.param(
            _FailFastCase(
                "@pytest.mark.cmd_mox(fail_fast=True)\n"
                '@pytest.mark.parametrize("cmd_mox", [{"fail_fast": False}], '
                "indirect=True)",
                "cmd_mox_fail_fast = true",
                ("--cmd-mox-fail-fast",),
                0,
            ),
            id="param-over-marker-and-cli",
        ),
        pytest.param(
            _FailFastCase(
                '@pytest.mark.parametrize("cmd_mox", [{"fail_fast": True}], '
                "indirect=True)",
                None,
                (),
                1,
            ),
            id="param-fail-fast-only",
        ),
        pytest.param(
            _FailFastCase(
                '@pytest.mark.parametrize("cmd_mox", '
                '[{"auto_lifecycle": True, "fail_fast": True}], indirect=True)',
                None,
                (),
                1,
            ),
            id="param-combined",
        ),
    ],
)
def test_fail_fast_configuration(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
    case: _FailFastCase,
) -> None:
    """Exercise fail-fast precedence through real shims and the fixture."""
    if case.ini_setting:
        pytester.makeini(f"[pytest]\n{case.ini_setting}\n")

    module = _with_decorator(
        _fail_fast_test_module(case.expected_returncode),
        case.decorator,
    )
    test_file = pytester.makepyfile(test_fail_fast=module)

    plugins: tuple[str, ...] = ("cmd_mox.pytest_plugin",) if case.cli_args else ()
    result = run_nested_pytester(
        *case.cli_args,
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
        plugins=plugins,
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*UnexpectedCommandError*"])


def test_unknown_fixture_param_key_is_rejected(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """A parameter dictionary with no recognised key fails fixture setup."""
    module = textwrap.dedent(
        """
        import pytest

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        @pytest.mark.parametrize("cmd_mox", [{"unexpected": True}], indirect=True)
        def test_mismatch(cmd_mox):
            pass
        """
    )
    test_file = pytester.makepyfile(test_unknown_param=module)

    result = run_nested_pytester(
        *_DISABLE_CI_PLUGINS,
        test_path=test_file,
    )

    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*must contain 'auto_lifecycle' or 'fail_fast'*"])
