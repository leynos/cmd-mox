"""Global test configuration and shared fixtures."""

from __future__ import annotations

import shlex
import socket
import sys
import tempfile
import typing as typ
from pathlib import Path

import pytest

import cmd_mox.environment
from cmd_mox import pytest_plugin
from cmd_mox.controller import Phase
from cmd_mox.pytest_plugin import _CmdMoxManager
from tests._mutmut_pytest_compat import (
    _install_mutmut_pytest_item_compatibility,
    _suppress_mutmut_hypothesis_executor_check,
)
from tests.helpers.pytest_plugin_stubs import (
    StubMox,
    StubMoxBehaviorConfig,
    StubRequest,
)

pytest_plugins = (
    "tests.steps.shim_management",
    "tests.steps.assertions",
    "tests.steps.command_config",
    "tests.steps.command_double_record",
    "tests.steps.command_double_replay",
    "tests.steps.command_execution",
    "tests.steps.controller_replay",
    "tests.steps.controller_setup",
    "tests.steps.documentation",
    "tests.steps.environment",
    "tests.steps.journal",
    "tests.steps.recording_session",
    "tests.steps.replay_session",
)

_REPOSITORY_ROOT = Path(__file__).resolve().parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from _pytest.pytester import RunResult

    from cmd_mox.environment import EnvironmentManager

_UNIX_SOCKETS_SUPPORTED: bool | None = None


def _can_bind_unix_socket() -> bool:
    """Return whether the platform allows binding Unix domain sockets.

    Returns
    -------
    bool
        ``True`` when a Unix-domain socket can be bound, otherwise ``False``.
    """
    if not hasattr(socket, "AF_UNIX"):
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sock_path = Path(tmp_dir) / "probe.sock"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(sock_path))
            except PermissionError:
                return False
            finally:
                sock.close()
                if sock_path.exists():
                    sock_path.unlink()
    except OSError:
        return False
    return True


def _unix_sockets_supported() -> bool:
    """Return whether Unix domain sockets can be bound, probing only once."""
    global _UNIX_SOCKETS_SUPPORTED
    if _UNIX_SOCKETS_SUPPORTED is None:
        _UNIX_SOCKETS_SUPPORTED = _can_bind_unix_socket()
    return _UNIX_SOCKETS_SUPPORTED


def _anchor_mutmut_source_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make cwd-relative mutmut paths absolute for the current scope."""
    mutmut_configuration = sys.modules.get("mutmut.configuration")
    if mutmut_configuration is None:
        return

    config_factory = typ.cast("typ.Any", getattr(mutmut_configuration, "Config", None))
    if config_factory is None:
        return

    mutmut_config = config_factory.get()
    package_root = Path(__file__).resolve().parent
    monkeypatch.setattr(
        mutmut_config,
        "source_paths",
        [
            path if path.is_absolute() else package_root / path
            for path in mutmut_config.source_paths
        ],
    )


@pytest.fixture(autouse=True)
def anchor_mutmut_source_paths_for_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep mutmut paths valid while tests can change cwd.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Restore the relative source paths after this test finishes.
    """
    _anchor_mutmut_source_paths(monkeypatch)


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers and cache platform capability checks."""
    _install_mutmut_pytest_item_compatibility()
    _suppress_mutmut_hypothesis_executor_check()
    config.addinivalue_line(
        "markers",
        "requires_unix_sockets: mark test as requiring Unix domain socket support",
    )
    _unix_sockets_supported()


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip tests needing Unix sockets when the platform disallows them."""
    if _unix_sockets_supported():
        return
    skip = pytest.mark.skip(
        reason="Unix domain sockets are not permitted in this environment"
    )
    for item in items:
        if "requires_unix_sockets" in item.keywords:
            item.add_marker(skip)


def _pytest_isolation_args(
    pytester: pytest.Pytester, config_path: Path
) -> tuple[str, ...]:
    """Return arguments pinning a nested run to *config_path* and pytester."""
    return (
        "-c",
        str(config_path),
        "--rootdir",
        str(pytester.path),
        "--confcutdir",
        str(pytester.path),
    )


@pytest.fixture
def ensure_pytester_ini(pytester: pytest.Pytester) -> cabc.Callable[[], Path]:
    """Return the pytester project's pytest config, writing one if absent.

    This is the only fixture that creates the inner configuration, so a test
    that depends on its own ``tox.ini`` keeps it: the existing file is
    returned untouched and a new one is written only when none exists.

    Parameters
    ----------
    pytester : pytest.Pytester
        Provide the temporary project directory.

    Returns
    -------
    cabc.Callable[[], Path]
        A command returning the existing or newly written config path.
    """

    def ensure() -> Path:
        """Return the inner config, creating it only when absent."""
        inner_ini = pytester.path / "tox.ini"
        if inner_ini.is_file():
            return inner_ini
        return pytester.makeini("[pytest]\n")

    return ensure


@pytest.fixture
def isolated_pytester_config_args(
    pytester: pytest.Pytester,
) -> cabc.Callable[[Path], tuple[str, ...]]:
    """Build CLI arguments that isolate pytest configuration to pytester.

    Use this instead of bare ``pytester.runpytest_inprocess`` when a nested
    run must ignore the outer checkout's configuration. The builder is a pure
    query: it never writes a file, so pass the path from
    :func:`ensure_pytester_ini`, or one the test authored, explicitly.

    Parameters
    ----------
    pytester : pytest.Pytester
        Provide the temporary project directory used as the root.

    Returns
    -------
    cabc.Callable[[Path], tuple[str, ...]]
        A builder returning the config, rootdir and confcutdir arguments for
        one nested pytest invocation.
    """

    def build_args(config_path: Path) -> tuple[str, ...]:
        """Return the isolation arguments for one nested pytest invocation."""
        return _pytest_isolation_args(pytester, config_path)

    return build_args


@pytest.fixture
def run_nested_pytester(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    ensure_pytester_ini: cabc.Callable[[], Path],
) -> cabc.Callable[..., RunResult]:
    """Create a nested pytest runner anchored to the outer invocation.

    Pytester changes the process cwd to its temporary project. Mutmut and
    other cwd-relative tools then resolve package paths from that directory,
    so the nested run restores the outer invocation cwd and pins its own
    configuration to the pytester project.

    Parameters
    ----------
    pytester : pytest.Pytester
        Create the temporary project and its inner pytest configuration.
    monkeypatch : pytest.MonkeyPatch
        Restore the pytester cwd after the nested in-process run.
    request : pytest.FixtureRequest
        Provide the outer invocation directory used by the nested run.
    ensure_pytester_ini : cabc.Callable[[], Path]
        Return the inner config, creating one only when the test has not.

    Returns
    -------
    cabc.Callable[..., RunResult]
        A runner accepting extra pytest arguments, an optional generated test
        path, and ``plugins`` for ``runpytest_inprocess``.
    """

    def run_nested(
        *args: str,
        test_path: Path | None = None,
        plugins: cabc.Sequence[object] = (),
    ) -> RunResult:
        """Run pytest in the pytester project from the outer invocation dir."""
        generated_path = pytester.path if test_path is None else test_path
        with monkeypatch.context() as scoped_monkeypatch:
            scoped_monkeypatch.chdir(request.config.invocation_params.dir)
            _anchor_mutmut_source_paths(scoped_monkeypatch)
            return pytester.runpytest_inprocess(
                *args,
                *_pytest_isolation_args(pytester, ensure_pytester_ini()),
                # Generated suites import the checkout's test helpers. The
                # installed distribution ships only `cmd_mox`, and nested
                # xdist workers start from a fresh sys.path, so name the
                # checkout through pytest's own `pythonpath` option, which
                # every process applies at start-up.
                "-o",
                # pytest splits this value with shlex, so quote the path to
                # keep spaces and Windows backslashes intact.
                f"pythonpath={shlex.quote(str(_REPOSITORY_ROOT))}",
                str(generated_path.resolve(strict=True)),
                plugins=plugins,
            )

    return run_nested


@pytest.fixture
def make_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Callable[..., _CmdMoxManager]:
    """Provide a factory building managers backed by a stub CmdMox.

    Returns
    -------
    cabc.Callable[..., _CmdMoxManager]
        Factory taking a stub request plus stub keyword arguments and
        returning a manager whose CmdMox dependency has been substituted.
    """

    def _make(request: StubRequest, **stub_kwargs: object) -> _CmdMoxManager:
        """Build a manager whose CmdMox is a stub configured by ``stub_kwargs``."""

        def _factory(
            *,
            verify_on_exit: bool = False,
            environment: EnvironmentManager | None = None,
            lifecycle_hint: str | None = None,
            fail_fast: bool = False,
        ) -> StubMox:
            """Build a stub CmdMox that accepts the real constructor keywords."""
            behavior_config = StubMoxBehaviorConfig(
                verify_on_exit=verify_on_exit,
                raise_on_exit=typ.cast("bool", stub_kwargs.get("raise_on_exit", False)),
                raise_on_verify=typ.cast(
                    "bool", stub_kwargs.get("raise_on_verify", False)
                ),
            )
            phase = typ.cast("Phase", stub_kwargs.get("phase", Phase.REPLAY))
            return StubMox(
                phase=phase,
                behavior=behavior_config,
                environment=environment,
                lifecycle_hint=lifecycle_hint,
                fail_fast=fail_fast,
            )

        monkeypatch.setattr(pytest_plugin, "CmdMox", _factory)
        manager = _CmdMoxManager(typ.cast("pytest.FixtureRequest", request))
        if not isinstance(manager.mox, StubMox):
            msg = "the manager must build a StubMox"
            raise TypeError(msg)
        return manager

    return _make


@pytest.fixture(autouse=True)
def reset_environment_manager_state() -> cabc.Generator[None, None, None]:
    """Ensure clean state for ``EnvironmentManager`` between tests."""
    cmd_mox.environment.EnvironmentManager.reset_active_manager()
    yield
    cmd_mox.environment.EnvironmentManager.reset_active_manager()


PARALLEL_ARTIFACT_ENV = "CMD_MOX_PARALLEL_ARTIFACT_DIR"


@pytest.fixture
def parallel_artifact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide a temporary directory for recording parallel test metadata.

    Returns
    -------
    pathlib.Path
        The path configured in ``CMD_MOX_PARALLEL_ARTIFACT_DIR``.
    """
    artifact_dir = tmp_path / "parallel-artifacts"
    monkeypatch.setenv(PARALLEL_ARTIFACT_ENV, str(artifact_dir))
    return artifact_dir
