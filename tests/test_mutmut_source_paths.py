"""Keep nested pytest sessions anchored to the mutation sandbox."""

from __future__ import annotations

import sys
import types
import typing as typ
from pathlib import Path

import pytest

pytest_plugins = ("pytester",)

if typ.TYPE_CHECKING:  # pragma: no cover - used only for type hints
    import collections.abc as cabc

    from _pytest.pytester import Pytester, RunResult

    class MutmutConfig(typ.Protocol):
        """Expose the source paths used by mutmut's cached config."""

        source_paths: list[Path]


def test_nested_pytester_anchors_cwd_and_configuration(
    pytester: Pytester,
    request: pytest.FixtureRequest,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Nested runs retain the invocation cwd and use pytester's ini file."""
    expected_ini = pytester.path / "tox.ini"
    expected_invocation_dir = Path(request.config.invocation_params.dir).resolve()
    package_root = Path(__file__).resolve().parent.parent
    test_file = pytester.makepyfile(
        f"""
        from pathlib import Path

        import cmd_mox

        expected_invocation_dir = Path({str(expected_invocation_dir)!r})
        package_root = Path({str(package_root)!r})

        def test_nested_roots(request):
            assert Path.cwd() == expected_invocation_dir, (
                "the nested run did not retain the outer invocation directory"
            )
            assert (package_root / "cmd_mox").is_dir(), (
                "the expected package directory is absent from the checkout root"
            )
            assert Path(cmd_mox.__file__).resolve().parent == (
                package_root / "cmd_mox"
            ), (
                "cmd_mox was imported from outside the checkout package root"
            )
            if expected_invocation_dir == package_root:
                assert Path("cmd_mox").is_dir(), (
                    "the process cwd does not contain the checkout package"
                )
            assert request.config.inipath == Path({str(expected_ini)!r}), (
                "the nested run did not use pytester's isolated ini file"
            )
        """
    )

    result = run_nested_pytester(test_path=test_file)
    result.assert_outcomes(passed=1, errors=0)


def test_nested_pytester_temporarily_anchors_mutmut_source_paths(
    pytester: Pytester,
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Anchor mutmut's cached source paths only during nested pytest."""
    package_root = Path(__file__).resolve().parent.parent
    with monkeypatch.context() as test_scope:
        mutmut_configuration = sys.modules.get("mutmut.configuration")
        if mutmut_configuration is None:
            mutmut_config = types.SimpleNamespace(source_paths=[Path("cmd_mox")])
            configuration_module = types.ModuleType("mutmut.configuration")
            configuration_module.__dict__["Config"] = types.SimpleNamespace(
                get=lambda: mutmut_config
            )
            test_scope.setitem(
                sys.modules, "mutmut.configuration", configuration_module
            )
        else:
            config_factory = vars(mutmut_configuration)["Config"]
            mutmut_config = config_factory.get()
            test_scope.setattr(mutmut_config, "source_paths", [Path("cmd_mox")])

        original_source_paths = list(mutmut_config.source_paths)

        def assert_anchored_source_paths(session: pytest.Session) -> None:
            """Assert mutmut source paths are absolute for the nested session."""
            del session
            assert mutmut_config.source_paths == [package_root / "cmd_mox"], (
                "mutmut source paths should be absolute during the nested run"
            )

        probe = types.SimpleNamespace(pytest_sessionstart=assert_anchored_source_paths)
        test_file = pytester.makepyfile("def test_nested():\n    assert True\n")
        result = run_nested_pytester(test_path=test_file, plugins=(probe,))
        result.assert_outcomes(passed=1, errors=0)
        assert mutmut_config.source_paths == original_source_paths, (
            "mutmut source paths should be restored after the nested run"
        )


def test_nested_pytester_anchors_each_mutmut_source_path(
    pytester: Pytester,
    monkeypatch: pytest.MonkeyPatch,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Anchor every relative path and leave an absolute path unchanged."""
    package_root = Path(__file__).resolve().parent.parent
    absolute_path = package_root / "examples"
    configured_paths = [Path("cmd_mox"), Path("tests"), absolute_path]
    with monkeypatch.context() as test_scope:
        mutmut_config = types.SimpleNamespace(source_paths=list(configured_paths))
        configuration_module = types.ModuleType("mutmut.configuration")
        configuration_module.__dict__["Config"] = types.SimpleNamespace(
            get=lambda: mutmut_config
        )
        test_scope.setitem(sys.modules, "mutmut.configuration", configuration_module)
        original_source_paths = list(mutmut_config.source_paths)

        def assert_each_path_is_anchored(session: pytest.Session) -> None:
            """Assert relative paths are anchored and the absolute one is kept."""
            del session
            assert mutmut_config.source_paths == [
                package_root / "cmd_mox",
                package_root / "tests",
                absolute_path,
            ], "each relative path should be anchored and absolute paths kept"

        probe = types.SimpleNamespace(pytest_sessionstart=assert_each_path_is_anchored)
        test_file = pytester.makepyfile("def test_nested():\n    assert True\n")
        result = run_nested_pytester(test_path=test_file, plugins=(probe,))
        result.assert_outcomes(passed=1, errors=0)
        assert mutmut_config.source_paths == original_source_paths, (
            "the original source paths should be restored after the nested run"
        )


@pytest.fixture(scope="module")
def relative_mutmut_source_paths() -> cabc.Iterator[MutmutConfig]:
    """Expose relative mutmut paths before a test's autouse fixtures run.

    Yields
    ------
    MutmutConfig
        The cached configuration with a relative package source path.
    """
    module_name = "mutmut.configuration"
    original_module = sys.modules.get(module_name)
    config_factory = (
        None if original_module is None else vars(original_module).get("Config")
    )
    is_fake_module = config_factory is None

    if is_fake_module:
        mutmut_config = types.SimpleNamespace(source_paths=[Path("cmd_mox")])
        configuration_module = types.ModuleType(module_name)
        configuration_module.__dict__["Config"] = types.SimpleNamespace(
            get=lambda: mutmut_config
        )
        sys.modules[module_name] = configuration_module
        original_source_paths = None
    else:
        mutmut_config = config_factory.get()
        original_source_paths = mutmut_config.source_paths
        mutmut_config.source_paths = [Path("cmd_mox")]

    try:
        yield mutmut_config
    finally:
        if original_source_paths is not None:
            mutmut_config.source_paths = original_source_paths
        if is_fake_module:
            if original_module is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = original_module


def test_mutmut_source_paths_stay_anchored_when_test_changes_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    relative_mutmut_source_paths: MutmutConfig,
) -> None:
    """Keep mutmut source paths valid through test-local cwd changes."""
    expected_source_paths = [Path(__file__).resolve().parent.parent / "cmd_mox"]
    assert relative_mutmut_source_paths.source_paths == expected_source_paths, (
        "mutmut source paths should be absolute during each test"
    )

    monkeypatch.chdir(tmp_path)

    assert relative_mutmut_source_paths.source_paths == expected_source_paths, (
        "changing cwd must not make mutmut source paths point into tmp_path"
    )
