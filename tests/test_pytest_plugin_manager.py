"""Unit tests for the internal cmd_mox pytest plugin manager."""

from __future__ import annotations

import dataclasses as dc
import os
import textwrap
import typing as typ
from unittest import mock

import pytest

from cmd_mox import pytest_plugin
from cmd_mox.controller import Phase
from cmd_mox.environment import EnvironmentManager
from cmd_mox.pytest_plugin import (
    STASH_CALL_FAILED,
    _CmdMoxManager,
)
from tests.helpers.pytest_plugin_stubs import (
    ExitSpyCmdMoxManager,
    FixtureWithWrapped,
    RequestKwargs,
    StubConfig,
    StubMarker,
    StubMox,
    StubNode,
    StubRequest,
    assert_lifecycle_calls,
    assert_teardown_sections,
)

pytest_plugins = ("pytester",)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from _pytest.pytester import RunResult


@pytest.fixture
def reset_exit_spy_manager_state() -> cabc.Iterator[None]:
    """Clear the spy's shared instance reference before and after each test.

    Yields
    ------
    None
        Test execution between the initial reset and the teardown reset.
    """
    ExitSpyCmdMoxManager.last_instance = None
    yield
    ExitSpyCmdMoxManager.last_instance = None


def test_cmd_mox_fixture_restores_path_on_replay_failure(
    pytester: pytest.Pytester,
    tmp_path: Path,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """Fixture teardown restores PATH after replay raises during setup."""
    original_path = os.environ.get("PATH", "")
    dump_path = tmp_path / "path_snapshot.txt"

    test_module = textwrap.dedent(
        f"""
        import os
        import pytest
        from pathlib import Path

        from cmd_mox.controller import CmdMox

        pytest_plugins = ("cmd_mox.pytest_plugin",)

        PATH_DUMP = Path({str(dump_path)!r})

        @pytest.fixture(autouse=True)
        def break_replay(monkeypatch):
            def _boom(self):
                PATH_DUMP.write_text(os.environ.get("PATH", ""))
                raise RuntimeError("replay boom")

            monkeypatch.setattr(CmdMox, "replay", _boom)

        def test_replay_failure(cmd_mox):
            assert False, "fixture should error before running"
        """
    )

    pytester.makepyfile(test_module)
    result = run_nested_pytester(test_path=pytester.path)
    result.assert_outcomes(errors=1)

    assert dump_path.exists(), "Expected dump_path.exists()"
    recorded_path = dump_path.read_text().strip()
    assert recorded_path != original_path, (
        "recorded_path should differ from original_path"
    )
    assert "cmdmox-" in recorded_path, "'cmdmox-' should be in recorded_path"
    assert os.environ.get("PATH", "") == original_path, (
        "os.environ.get('PATH', '') should equal original_path"
    )


@pytest.mark.usefixtures("reset_exit_spy_manager_state")
def test_cmd_mox_fixture_marks_injected_keyboardinterrupt_as_body_failure(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """An injected generator interruption is recorded before propagation."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    # Install the StubMox factory used when the fixture creates the spy manager.
    make_manager(request, raise_on_verify=True)

    with (
        mock.patch.object(pytest_plugin, "skip_if_unsupported", return_value=None),
        mock.patch.object(pytest_plugin, "_CmdMoxManager", ExitSpyCmdMoxManager),
    ):
        fixture = typ.cast("FixtureWithWrapped", pytest_plugin.cmd_mox).__wrapped__
        generator = fixture(typ.cast("pytest.FixtureRequest", request))
        next(generator)
        interruption = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt) as raised:
            generator.throw(interruption)

    manager = ExitSpyCmdMoxManager.last_instance
    assert manager is not None, "manager should not be None"
    assert manager.body_failed_values == [True], (
        "manager.body_failed_values should equal [True]"
    )
    assert manager.body_exceptions == [interruption], (
        "manager.body_exceptions should equal [interruption]"
    )
    assert raised.value is interruption, "raised.value should be interruption"
    assert interruption.__notes__ == [
        "cmd-mox verification also failed: verify boom"
    ], "Interruption must retain the verification failure"
    assert_teardown_sections(
        node,
        ("teardown", "cmd_mox verification", "RuntimeError: verify boom"),
    )


@pytest.mark.usefixtures("reset_exit_spy_manager_state")
@pytest.mark.parametrize(
    "interruption_type",
    [
        pytest.param(KeyboardInterrupt, id="keyboard-interrupt"),
        pytest.param(SystemExit, id="system-exit"),
    ],
)
def test_cmd_mox_fixture_marks_setup_baseexception_as_body_failure(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    interruption_type: type[BaseException],
) -> None:
    """Setup interrupts are recorded before the fixture re-raises them."""
    request = StubRequest(config=StubConfig())
    make_manager(request)
    interruption = interruption_type()

    with (
        mock.patch.object(pytest_plugin, "skip_if_unsupported", return_value=None),
        mock.patch.object(pytest_plugin, "_CmdMoxManager", ExitSpyCmdMoxManager),
        mock.patch.object(ExitSpyCmdMoxManager, "enter", side_effect=interruption),
    ):
        fixture = typ.cast("FixtureWithWrapped", pytest_plugin.cmd_mox).__wrapped__
        generator = fixture(typ.cast("pytest.FixtureRequest", request))

        with pytest.raises(interruption_type) as raised:
            next(generator)

    manager = ExitSpyCmdMoxManager.last_instance
    assert manager is not None, "manager should not be None"
    assert manager.body_failed_values == [True], (
        "manager.body_failed_values should equal [True]"
    )
    assert raised.value is interruption, "raised.value should be interruption"


def test_enter_cmd_mox_replays_when_enabled(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Manager enters context and replays when auto lifecycle is enabled."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)

    manager.enter()

    stub = typ.cast("StubMox", manager.mox)
    assert_lifecycle_calls(stub, enter=1, replay=1)
    assert stub.lifecycle_hint == pytest_plugin._AUTO_LIFECYCLE_HINT, (
        "automatic mode must supply the lifecycle hint"
    )
    assert stub.verify_on_exit is False, "verification must stay in the manager"


def test_manager_constructs_the_controller_from_resolved_flags(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manager forwards the worker environment and resolved flags."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    request = StubRequest(
        config=StubConfig(workerinput={"workerid": "gw-ctor"}),
        param={"auto_lifecycle": True, "fail_fast": True},
    )
    manager = make_manager(request)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.verify_on_exit is False, "verify_on_exit must stay disabled"
    assert stub.fail_fast is True, "fail_fast must be forwarded"
    environment = stub.environment
    assert isinstance(environment, EnvironmentManager), (
        "the manager must inject an EnvironmentManager"
    )
    assert environment._prefix == f"cmdmox-gw-ctor-{os.getpid()}-", (
        "the manager must inject its worker-scoped environment"
    )


@pytest.mark.parametrize(
    "request_kwargs",
    [
        pytest.param(
            {"node": StubNode(marker=StubMarker(auto_lifecycle=False))},
            id="marker-override",
        ),
        pytest.param(
            {"param": {"auto_lifecycle": False}},
            id="param-override",
        ),
    ],
)
def test_enter_cmd_mox_auto_lifecycle_overrides(
    make_manager: cabc.Callable[..., _CmdMoxManager], request_kwargs: RequestKwargs
) -> None:
    """Marker and fixture parameter overrides disable automatic replay."""
    request = StubRequest(config=StubConfig(), **request_kwargs)
    manager = make_manager(request)

    assert not manager.auto_lifecycle, "Unexpected manager.auto_lifecycle"
    assert manager.mox._lifecycle_hint is None, "hint must be omitted in manual mode"

    manager.enter()

    stub = typ.cast("StubMox", manager.mox)
    assert_lifecycle_calls(stub, enter=1, replay=0)


def test_exit_cmd_mox_verifies_when_needed(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Replay phase triggers verification during teardown."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)

    manager.enter()
    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.verify_calls == 1, "stub.verify_calls should equal 1"
    assert stub.exit_calls == [(None, None, None)], (
        "stub.exit_calls should equal [(None, None, None)]"
    )


def test_exit_cmd_mox_skips_verification_when_phase_not_replay(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Manager avoids redundant verification once phase has advanced."""
    request = StubRequest(config=StubConfig())
    manager = make_manager(request)

    manager.enter()
    stub = typ.cast("StubMox", manager.mox)
    stub.phase = Phase.VERIFY

    manager.exit(body_failed=False)

    assert stub.verify_calls == 0, "stub.verify_calls should equal 0"


def test_exit_cmd_mox_records_verify_error_when_test_failed(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Verification errors surface as teardown sections when body fails."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)

    manager.enter()
    manager.exit(body_failed=True)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.verify_calls == 1, "stub.verify_calls should equal 1"
    assert_teardown_sections(
        node, ("teardown", "cmd_mox verification", "RuntimeError: verify boom")
    )


def test_exit_cmd_mox_records_verify_error_when_call_stage_failed(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Call-stage failure suppresses verify error and records a section."""
    node = StubNode()
    request = StubRequest(config=StubConfig(), node=node)
    manager = make_manager(request, raise_on_verify=True)

    manager.enter()
    # Simulate pytest_runtest_makereport storing call failure on the node.
    node.stash[STASH_CALL_FAILED] = True

    # Should not raise; error is suppressed and recorded as a teardown section.
    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.verify_calls == 1, "stub.verify_calls should equal 1"
    assert_teardown_sections(
        node, ("teardown", "cmd_mox verification", "RuntimeError: verify boom")
    )
    # Stash flag is consumed and cleared
    assert STASH_CALL_FAILED not in node.stash, (
        "STASH_CALL_FAILED should be absent from node.stash"
    )


def test_enter_cmd_mox_param_override_precedes_marker(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Fixture param takes precedence over marker configuration."""
    marker = StubMarker(auto_lifecycle=True)
    request = StubRequest(
        config=StubConfig(),
        node=StubNode(marker=marker),
        param={"auto_lifecycle": False},
    )
    manager = make_manager(request)

    assert not manager.auto_lifecycle, "Unexpected manager.auto_lifecycle"

    manager.enter()

    stub = typ.cast("StubMox", manager.mox)
    assert_lifecycle_calls(stub, enter=1, replay=0)


@dc.dataclass(slots=True, frozen=True)
class _PrecedenceCase:
    """One row of the fail-fast precedence truth table."""

    config: StubConfig
    marker_kwargs: dict[str, bool]
    param: dict[str, bool] | None
    expected: bool


def _precedence_case(
    config: StubConfig,
    *,
    marker_kwargs: dict[str, bool] | None = None,
    param: dict[str, bool] | None = None,
    expected: bool,
) -> _PrecedenceCase:
    """Build a precedence case, defaulting the unset sources."""
    return _PrecedenceCase(
        config=config,
        marker_kwargs={} if marker_kwargs is None else marker_kwargs,
        param=param,
        expected=expected,
    )


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_precedence_case(StubConfig(), expected=False), id="default-off"),
        pytest.param(
            _precedence_case(StubConfig(fail_fast_ini=True), expected=True),
            id="ini-enables",
        ),
        pytest.param(
            _precedence_case(
                StubConfig(fail_fast_ini=False, fail_fast_cli=True), expected=True
            ),
            id="cli-over-ini",
        ),
        pytest.param(
            _precedence_case(
                StubConfig(fail_fast_ini=True, fail_fast_cli=False),
                marker_kwargs={"fail_fast": True},
                expected=True,
            ),
            id="marker-over-cli-and-ini",
        ),
        pytest.param(
            _precedence_case(
                StubConfig(fail_fast_ini=True, fail_fast_cli=True),
                marker_kwargs={"fail_fast": True},
                param={"fail_fast": False},
                expected=False,
            ),
            id="param-over-marker",
        ),
    ],
)
def test_fail_fast_resolution_precedence(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    case: _PrecedenceCase,
) -> None:
    """Fail-fast resolves independently from parameter, marker, CLI, then ini."""
    request = StubRequest(
        config=case.config,
        node=StubNode(marker=StubMarker(**case.marker_kwargs)),
        param=case.param,
    )
    manager = make_manager(request)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.fail_fast is case.expected, "fail_fast must follow the precedence order"


_NO_PARAM: typ.Final[object] = object()


@dc.dataclass(slots=True, frozen=True)
class _RejectedOverrideCase:
    """One invalid override source and its expected error message."""

    marker_kwargs: dict[str, object]
    param: object
    expected: str


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _RejectedOverrideCase(
                marker_kwargs={"auto_lifecycle": "yes"},
                param=_NO_PARAM,
                expected=(
                    "cmd_mox marker keyword 'auto_lifecycle' must be a bool, got str"
                ),
            ),
            id="marker-string",
        ),
        pytest.param(
            _RejectedOverrideCase(
                marker_kwargs={"auto_lifecycle": None},
                param=_NO_PARAM,
                expected=(
                    "cmd_mox marker keyword 'auto_lifecycle' must be a bool, "
                    "got NoneType"
                ),
            ),
            id="marker-none",
        ),
        pytest.param(
            _RejectedOverrideCase(
                marker_kwargs={},
                param={"fail_fast": "False"},
                expected=(
                    "cmd_mox fixture parameter 'fail_fast' must be a bool, got str"
                ),
            ),
            id="parameter-string",
        ),
    ],
)
def test_invalid_override_values_are_rejected(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    case: _RejectedOverrideCase,
) -> None:
    """Values that only look boolean must not be coerced."""
    node = StubNode(marker=StubMarker(**case.marker_kwargs))
    if case.param is _NO_PARAM:
        request = StubRequest(config=StubConfig(), node=node)
    else:
        request = StubRequest(config=StubConfig(), node=node, param=case.param)

    with pytest.raises(TypeError) as excinfo:
        make_manager(request)

    assert str(excinfo.value) == case.expected, (
        "the message must name the rejected source and its type"
    )


@pytest.mark.parametrize(
    ("param", "type_name"),
    [
        pytest.param(1, "int", id="int"),
        pytest.param("True", "str", id="str"),
        pytest.param(1.5, "float", id="float"),
    ],
)
def test_unsupported_fixture_param_type_is_rejected(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    param: object,
    type_name: str,
) -> None:
    """A parameter that is neither a bool nor a dict names its type."""
    request = StubRequest(config=StubConfig(), param=param)

    with pytest.raises(TypeError) as excinfo:
        make_manager(request)

    expected = (
        "cmd_mox fixture param must be a bool or dict with 'auto_lifecycle' "
        f"or 'fail_fast' key, got {type_name}"
    )
    assert str(excinfo.value) == expected, (
        "the message must name the unsupported parameter type"
    )


@pytest.mark.parametrize("source", ["marker", "cli", "ini"])
def test_explicit_none_param_falls_back_to_lower_precedence(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    source: str,
) -> None:
    """An explicit ``param=None`` is present but still defers to other sources."""
    match source:
        case "marker":
            request = StubRequest(
                config=StubConfig(),
                node=StubNode(marker=StubMarker(auto_lifecycle=False)),
                param=None,
            )
        case "cli":
            request = StubRequest(config=StubConfig(cli=False), param=None)
        case _:
            request = StubRequest(config=StubConfig(ini=False), param=None)

    manager = make_manager(request)

    assert manager.auto_lifecycle is False, "None must not override a lower source"
    manager.enter()
    manager.exit(body_failed=False)
    stub = typ.cast("StubMox", manager.mox)
    assert_lifecycle_calls(stub, enter=1, replay=0)
    assert stub.verify_calls == 0, "manual mode must not verify"


@pytest.mark.parametrize(
    ("param", "expect_automatic"),
    [
        pytest.param({"auto_lifecycle": True}, True, id="true"),
        pytest.param({"auto_lifecycle": False}, False, id="false"),
    ],
)
def test_param_dict_auto_lifecycle_controls_lifecycle(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    *,
    param: dict[str, bool],
    expect_automatic: bool,
) -> None:
    """The parameter's boolean value decides replay and verification."""
    request = StubRequest(config=StubConfig(ini=False), param=param)
    manager = make_manager(request)

    assert manager.auto_lifecycle is expect_automatic, (
        "the fixture parameter must decide the automatic lifecycle"
    )
    manager.enter()
    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    expected_calls = int(expect_automatic)
    assert_lifecycle_calls(stub, enter=1, replay=expected_calls)
    assert stub.verify_calls == expected_calls, "verification must follow the flag"


@pytest.mark.parametrize(
    ("ini_enabled", "expect_automatic"),
    [
        pytest.param(True, True, id="ini-defaults-on"),
        pytest.param(False, False, id="ini-defaults-off"),
    ],
)
def test_bare_marker_inherits_the_ini_default(
    make_manager: cabc.Callable[..., _CmdMoxManager],
    *,
    ini_enabled: bool,
    expect_automatic: bool,
) -> None:
    """A marker with no arguments must not select a value of its own."""
    request = StubRequest(
        config=StubConfig(ini=ini_enabled),
        node=StubNode(marker=StubMarker()),
    )

    manager = make_manager(request)

    assert manager.auto_lifecycle is expect_automatic, (
        "a bare marker must inherit the ini default"
    )


@pytest.mark.requires_unix_sockets
def test_manual_lifecycle_defers_verification_to_the_test(
    pytester: pytest.Pytester,
    run_nested_pytester: cabc.Callable[..., RunResult],
) -> None:
    """A manual-mode test may replay without the fixture verifying it later."""
    test_file = pytester.makepyfile(
        test_manual=textwrap.dedent(
            """
            import pytest

            pytest_plugins = ("cmd_mox.pytest_plugin",)

            @pytest.mark.parametrize("cmd_mox", [False], indirect=True)
            def test_replays_without_verifying(cmd_mox):
                cmd_mox.mock("never-called").returns(stdout="nope")
                cmd_mox.replay()
            """
        )
    )

    result = run_nested_pytester(test_path=test_file)

    result.assert_outcomes(passed=1)


def test_fail_fast_only_param_keeps_lifecycle_default(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A fail-fast-only parameter leaves auto lifecycle at its ini default."""
    request = StubRequest(config=StubConfig(), param={"fail_fast": True})
    manager = make_manager(request)

    stub = typ.cast("StubMox", manager.mox)
    assert manager.auto_lifecycle, "auto lifecycle must keep its ini default"
    assert stub.fail_fast, "fail_fast must be applied from the parameter"


def test_combined_param_dict_sets_both_flags(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A parameter dictionary may configure both flags at once."""
    request = StubRequest(
        config=StubConfig(),
        param={"auto_lifecycle": False, "fail_fast": True},
    )
    manager = make_manager(request)

    stub = typ.cast("StubMox", manager.mox)
    assert not manager.auto_lifecycle, "auto lifecycle must be disabled"
    assert stub.fail_fast, "fail_fast must be enabled"


def test_param_dict_ignores_extra_keys(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """Unrecognised keys are ignored once a recognised key is present."""
    request = StubRequest(
        config=StubConfig(),
        param={"fail_fast": True, "unexpected": True},
    )
    manager = make_manager(request)

    manager.enter()
    manager.exit(body_failed=False)

    stub = typ.cast("StubMox", manager.mox)
    assert stub.fail_fast, "recognised keys must still be applied"
    assert_lifecycle_calls(stub, enter=1, replay=1)
    assert stub.verify_calls == 1, "auto lifecycle must keep its ini default"


def test_param_dict_without_recognised_key_is_rejected(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """A dictionary with no recognised key remains a configuration error."""
    request = StubRequest(config=StubConfig(), param={"unexpected": True})

    with pytest.raises(TypeError) as excinfo:
        make_manager(request)

    assert str(excinfo.value) == (
        "cmd_mox fixture param dict must contain 'auto_lifecycle' or "
        "'fail_fast' key, got keys: ['unexpected']"
    ), "the message must list the unrecognised keys"


def test_auto_lifecycle_hint_explains_override_precedence(
    make_manager: cabc.Callable[..., _CmdMoxManager],
) -> None:
    """The lifecycle hint makes higher-precedence opt-outs clear."""
    request = StubRequest(
        config=StubConfig(cli=False, ini=False),
        node=StubNode(marker=StubMarker(auto_lifecycle=True)),
        param={"auto_lifecycle": True},
    )
    manager = make_manager(request)

    assert manager.auto_lifecycle, "Expected manager.auto_lifecycle"
    hint = manager.mox._lifecycle_hint
    expected_hint = (
        "Disable the most specific active setting: pass False (or "
        "{'auto_lifecycle': False}) as the cmd_mox fixture parameter, use "
        "@pytest.mark.cmd_mox(auto_lifecycle=False), pass "
        "--no-cmd-mox-auto-lifecycle, or set the "
        "cmd_mox_auto_lifecycle ini option to false. Fixture parameters "
        "override markers, markers override the CLI, and the CLI overrides "
        "the ini option."
    )
    assert hint == expected_hint, "auto lifecycle hint must explain precedence"
