"""Behavioural test of the cmd_mox pytest plug-in, expressed with pytest-bdd."""

from __future__ import annotations

import dataclasses as dc
import textwrap
import typing as typ
from pathlib import Path

import pytest
from pytest_bdd import given, scenario, then, when

import cmd_mox as cmd_mox_package
from tests.helpers.pytest_plugin import (
    NOTE_TEARDOWN_SECTION,
    load_parallel_suite,
    note_probe_conftest,
    note_probe_module,
    read_note_probe,
    read_parallel_records,
)

if typ.TYPE_CHECKING:  # pragma: no cover - used for type checking only
    import collections.abc as cabc

    from _pytest.pytester import Pytester, RunResult

FEATURES_DIR = Path(__file__).resolve().parent.parent / "features"

pytestmark = [pytest.mark.requires_unix_sockets]
pytest_plugins = ("pytester",)


@scenario(str(FEATURES_DIR / "pytest_plugin.feature"), "cmd_mox fixture basic usage")
def test_cmd_mox_plugin() -> None:
    """Bind scenario steps for the pytest plugin."""
    pass


@scenario(
    str(FEATURES_DIR / "pytest_plugin.feature"),
    "automatic lifecycle errors explain how to opt out",
)
def test_auto_lifecycle_error_hint() -> None:
    """Bind the automatic lifecycle error hint scenario."""
    pass


@scenario(
    str(FEATURES_DIR / "pytest_plugin.feature"),
    "parallel tests use isolated shim directories and sockets",
)
def test_cmd_mox_parallel_isolation() -> None:
    """Bind scenario steps for the parallel isolation scenario."""
    pass


@scenario(
    str(FEATURES_DIR / "pytest_plugin.feature"),
    "fail-fast mock mismatches fail at call time",
)
def test_cmd_mox_fail_fast_rejection() -> None:
    """Bind scenario steps for the fail-fast mismatch scenario."""
    pass


@scenario(
    str(FEATURES_DIR / "pytest_plugin.feature"),
    "mismatched mock calls defer to verification by default",
)
def test_cmd_mox_deferred_mismatch() -> None:
    """Bind scenario steps for the default deferred mismatch scenario."""
    pass


@scenario(
    str(FEATURES_DIR / "pytest_plugin.feature"),
    "verification failure is noted on a failing test body",
)
def test_cmd_mox_verification_note() -> None:
    """Bind scenario steps for the suppressed verification note."""
    pass


@dc.dataclass(slots=True)
class ParallelSuite:
    """Paths for the generated parallel isolation test suite."""

    test_file: Path
    artifact_dir: Path


TEST_CODE = textwrap.dedent(
    """
    import os
    import subprocess
    import pytest

    pytest_plugins = ("cmd_mox.pytest_plugin",)

    def test_example(cmd_mox):
        cmd_mox.stub("hello").returns(stdout="hi")
        shim_dir = cmd_mox.environment.shim_dir
        assert shim_dir is not None
        shim_name = "hello.cmd" if os.name == "nt" else "hello"
        res = subprocess.run(
            [str(shim_dir / shim_name)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == "hi"
    """
)


@given("a temporary test file using the cmd_mox fixture", target_fixture="test_file")
def create_test_file(pytester: Pytester) -> Path:
    """Write the example test file.

    Returns
    -------
    Path
        The path to the generated pytest module.
    """
    return pytester.makepyfile(TEST_CODE)


@given(
    "a pytest test that manually replays with auto lifecycle",
    target_fixture="test_file",
)
def create_manual_replay_test_file(pytester: Pytester) -> Path:
    """Generate coverage for default replay idempotence and post-verify failure.

    Returns
    -------
    Path
        The generated pytest module.
    """
    test_code = textwrap.dedent(
        """
        import os
        import subprocess
        import pytest

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        def test_replay_after_verify_is_rejected(cmd_mox):
            cmd_mox.mock("hello").with_args().returns(stdout="hi")
            # The plugin has already replayed; this call intentionally checks
            # that replaying again during the replay phase is a no-op.
            cmd_mox.replay()
            shim_dir = cmd_mox.environment.shim_dir
            assert shim_dir is not None
            shim_name = "hello.cmd" if os.name == "nt" else "hello"
            subprocess.run(
                [str(shim_dir / shim_name)],
                capture_output=True,
                text=True,
                check=True,
            )
            cmd_mox.verify()
            cmd_mox.replay()
        """
    )
    return pytester.makepyfile(test_code)


_MISMATCH_TEST_TEMPLATE = """
import os
import subprocess

import pytest

pytest_plugins = ("cmd_mox.pytest_plugin",)


{decorator}def test_mismatch(cmd_mox):
    cmd_mox.mock("git").with_args("status").returns(stdout="clean")
    shim_dir = cmd_mox.environment.shim_dir
    assert shim_dir is not None
    shim_name = "git.cmd" if os.name == "nt" else "git"
    result = subprocess.run(
        [str(shim_dir / shim_name), "push"],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == {returncode}
    assert result.stdout.strip() == {stdout!r}
{stderr_check}
"""


def _mismatch_test_module(*, fail_fast: bool) -> str:
    """Return a test module observing one mismatched mock call."""
    stderr_check = (
        '    assert "No mock expectation matches: git push" in result.stderr'
        if fail_fast
        else ""
    )
    return _MISMATCH_TEST_TEMPLATE.format(
        decorator="@pytest.mark.cmd_mox(fail_fast=True)\n" if fail_fast else "",
        returncode=1 if fail_fast else 0,
        stdout="" if fail_fast else "clean",
        stderr_check=stderr_check,
    )


@given(
    "a temporary test file using fail-fast mock handling",
    target_fixture="test_file",
)
def create_fail_fast_test_file(pytester: Pytester) -> Path:
    """Write a test file whose mock rejects mismatches at call time.

    Returns
    -------
    Path
        The generated pytest module.
    """
    return pytester.makepyfile(_mismatch_test_module(fail_fast=True))


@given(
    "a temporary test file using default mock handling",
    target_fixture="test_file",
)
def create_default_mock_test_file(pytester: Pytester) -> Path:
    """Write a test file whose mock defers mismatch reporting to verify().

    Returns
    -------
    Path
        The generated pytest module.
    """
    return pytester.makepyfile(_mismatch_test_module(fail_fast=False))


@given(
    "a temporary test file with a failing body and an unfulfilled mock",
    target_fixture="test_file",
)
def create_failing_body_test_file(pytester: Pytester) -> Path:
    """Write a failing test and a conftest that captures the call note.

    Returns
    -------
    Path
        The generated pytest module.
    """
    pytester.makeconftest(note_probe_conftest(pytester.path / "note.json"))
    return pytester.makepyfile(note_probe_module())


@when("I run pytest on the file", target_fixture="result")
def run_pytest(
    test_file: Path,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> RunResult:
    """Run the inner pytest instance.

    Returns
    -------
    RunResult
        The result of the inner pytest run.
    """
    return run_nested_pytester(test_path=test_file)


@then("the run should pass")
def assert_success(result: RunResult) -> None:
    """Assert that the test passed."""
    result.assert_outcomes(passed=1)


@then("the fail-fast run should fail verification after a rejected call")
def assert_fail_fast_rejection(result: RunResult) -> None:
    """Assert the body saw a rejection and teardown reported it."""
    result.assert_outcomes(passed=1, errors=1)
    output = result.stdout.str()
    assert "UnexpectedCommandError" in output, (
        "'UnexpectedCommandError' should be in output"
    )
    assert "git('push')" in output, "\"git('push')\" should be in output"
    assert "arguments ['push'] != ['status']" in output, (
        "\"arguments ['push'] != ['status']\" should be in output"
    )


@then("the deferred run should answer the call and fail verification")
def assert_deferred_mismatch(result: RunResult) -> None:
    """Assert the body saw the canned response and teardown reported the call."""
    result.assert_outcomes(passed=1, errors=1)
    output = result.stdout.str()
    assert "UnexpectedCommandError" in output, (
        "'UnexpectedCommandError' should be in output"
    )
    assert "git('push')" in output, "\"git('push')\" should be in output"


@then("the failure output should note the suppressed verification failure")
def assert_verification_failure_note(result: RunResult, test_file: Path) -> None:
    """Assert the body failure carries the note and reports verification."""
    result.assert_outcomes(failed=1)
    record = read_note_probe(test_file.with_name("note.json"))
    assert record.type == "AssertionError", record.type
    assert record.notes, record.notes
    assert record.notes[0].startswith("cmd-mox verification also failed:"), record.notes
    assert NOTE_TEARDOWN_SECTION in record.sections, record.sections
    output = result.stdout.str()
    assert "AssertionError: body boom" in output, (
        "'AssertionError: body boom' should be in output"
    )
    assert "UnfulfilledExpectationError" in output, (
        "'UnfulfilledExpectationError' should be in output"
    )
    assert NOTE_TEARDOWN_SECTION in output, "NOTE_TEARDOWN_SECTION should be in output"
    assert "cmd_mox teardown failure" not in output, (
        "'cmd_mox teardown failure' should be absent from output"
    )


@then("the failure should explain how to disable auto lifecycle")
def assert_auto_lifecycle_error_hint(result: RunResult) -> None:
    """Assert that the lifecycle error names every manual-mode opt-out."""
    result.assert_outcomes(failed=1)
    expected_hint_parts = (
        "Cannot call replay(): not in 'record' phase (current phase: verify)",
        "Disable the most specific active setting",
        "cmd_mox fixture parameter",
        "@pytest.mark.cmd_mox(auto_lifecycle=False)",
        "--no-cmd-mox-auto-lifecycle",
        "cmd_mox_auto_lifecycle",
        "Fixture parameters override markers",
    )
    result.stdout.fnmatch_lines(["*--no-cmd-mox-auto-lifecycle*"])
    normalized_output = " ".join(result.stdout.str().split())
    for part in expected_hint_parts:
        assert part in normalized_output, f"missing lifecycle hint text: {part}"


@given(
    "a pytest suite exercising concurrent cmd_mox tests",
    target_fixture="parallel_suite",
)
def create_parallel_suite(
    pytester: Pytester, parallel_artifact_dir: Path
) -> ParallelSuite:
    """Generate a pytest module that runs under multiple workers.

    Returns
    -------
    ParallelSuite
        The generated test file and its artifact directory.
    """
    pytest.importorskip("xdist")
    test_file = pytester.makepyfile(load_parallel_suite())
    return ParallelSuite(test_file=test_file, artifact_dir=parallel_artifact_dir)


@when("I run pytest with 2 workers", target_fixture="parallel_result")
def run_pytest_parallel(
    parallel_suite: ParallelSuite,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> RunResult:
    """Execute the generated suite with pytest-xdist.

    Returns
    -------
    RunResult
        The result of the parallel pytest run.
    """
    return run_nested_pytester(
        "-n2",
        "-s",
        test_path=parallel_suite.test_file,
    )


@then("each worker should use isolated shim directories and sockets")
def assert_parallel_isolation(
    parallel_suite: ParallelSuite,
    parallel_result: RunResult,
    request: pytest.FixtureRequest,
) -> None:
    """Assert that shim directories and sockets are unique per worker."""
    parallel_result.assert_outcomes(passed=2)
    records = read_parallel_records(parallel_suite.artifact_dir)
    assert len(records) == 2, "len(records) should equal 2"
    assert {record.label for record in records} == {"alpha", "beta"}, (
        "{record.label for record in records} should equal {'alpha', 'beta'}"
    )

    shim_dirs = {record.shim_dir for record in records}
    sockets = {record.socket for record in records}
    workers = {record.worker for record in records}

    assert len(shim_dirs) == len(records), "len(shim_dirs) should equal len(records)"
    assert len(sockets) == len(records), "len(sockets) should equal len(records)"
    assert len(workers) == len(records), "len(workers) should equal len(records)"

    expected_cwd = Path(request.config.invocation_params.dir).resolve()
    expected_package_origin = Path(cmd_mox_package.__file__).resolve()
    for record in records:
        assert record.cwd == expected_cwd, "record.cwd should equal expected_cwd"
        assert record.package_origin == expected_package_origin, (
            "record.package_origin should equal expected_package_origin"
        )
        assert record.socket.parent == record.shim_dir, (
            "record.socket.parent should equal record.shim_dir"
        )
        assert not record.shim_dir.exists(), "Unexpected record.shim_dir.exists()"
        assert not record.socket.exists(), "Unexpected record.socket.exists()"
