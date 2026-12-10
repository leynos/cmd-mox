"""Pytest plugin providing the ``cmd_mox`` fixture."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import typing as typ

import pytest

from ._pytest_flags import resolve_flags
from .controller import CmdMox, Phase
from .environment import EnvironmentManager
from .errors import add_verification_failure_note
from .platform import skip_if_unsupported

if typ.TYPE_CHECKING:
    import collections.abc as cabc

logger = logging.getLogger(__name__)

# Kept in the plugin so the generic controller remains pytest-independent.
_AUTO_LIFECYCLE_HINT: typ.Final[str] = (
    "Disable the most specific active setting: pass False (or "
    "{'auto_lifecycle': False}) as the cmd_mox fixture parameter, "
    "use @pytest.mark.cmd_mox(auto_lifecycle=False), pass "
    "--no-cmd-mox-auto-lifecycle, or set the "
    "cmd_mox_auto_lifecycle ini option to false. Fixture parameters "
    "override markers, markers override the CLI, and the CLI "
    "overrides the ini option."
)

# Stash keys to record per-item call-stage failure state. The exception is
# retained so teardown can annotate it when verification is suppressed. It is
# stored for every failed call because the fixture may be requested dynamically
# with ``request.getfixturevalue("cmd_mox")``, which is absent from
# ``item.fixturenames``; the manager consumes it only when the fixture entered.
STASH_CALL_FAILED: pytest.StashKey[bool] = pytest.StashKey()
STASH_CALL_EXCEPTION: pytest.StashKey[BaseException] = pytest.StashKey()


def _release_call_failure_stash(item: pytest.Item) -> None:
    """Remove call-stage failure state once the item's teardown ends."""
    stash = item.stash
    if STASH_CALL_FAILED in stash:
        del stash[STASH_CALL_FAILED]
    if STASH_CALL_EXCEPTION in stash:
        del stash[STASH_CALL_EXCEPTION]


def _build_worker_prefix(config: pytest.Config) -> str:
    """Return an environment-manager prefix scoped to the current worker.

    Parameters
    ----------
    config : pytest.Config
        Pytest configuration used to identify the active worker.

    Returns
    -------
    str
        Prefix incorporating the worker identifier and process ID.
    """
    worker_id = os.getenv("PYTEST_XDIST_WORKER")
    if worker_id is None:
        worker_input = getattr(config, "workerinput", None)
        wid = None
        if isinstance(worker_input, dict):
            wid = worker_input.get("workerid")
        else:
            wid = getattr(worker_input, "workerid", None)
        worker_id = "main" if wid is None else str(wid)
    safe = _sanitize_worker_id(str(worker_id))
    return f"cmdmox-{safe}-{os.getpid()}-"


def _sanitize_worker_id(value: str) -> str:
    """Collapse worker identifiers to filesystem-safe characters.

    Parameters
    ----------
    value : str
        Worker identifier to sanitise.

    Returns
    -------
    str
        Identifier containing only filesystem-safe characters.
    """
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value)


def _aggregate_teardown_errors(
    verify_error: Exception | None, exit_error: Exception | None
) -> list[tuple[str, Exception]]:
    """Collect teardown errors for aggregation and reporting.

    Parameters
    ----------
    verify_error, exit_error : Exception or None
        Errors captured during verification and controller cleanup.

    Returns
    -------
    list[tuple[str, Exception]]
        Non-``None`` errors labelled by teardown stage.
    """
    errors: list[tuple[str, Exception]] = []
    if verify_error is not None:
        errors.append(("verification", verify_error))
    if exit_error is not None:
        errors.append(("cleanup", exit_error))
    return errors


def _format_teardown_failure(
    errors: list[tuple[str, Exception]], *, nodeid: str | None = None
) -> str:
    """Format an aggregated error message for pytest failures.

    Parameters
    ----------
    errors : list[tuple[str, Exception]]
        Stage-labelled teardown errors.
    nodeid : str, optional
        Pytest node identifier to include in the message.

    Returns
    -------
    str
        Human-readable failure message.
    """
    if not errors:
        return "cmd_mox teardown failure"
    if len(errors) == 1:
        return _format_single_error(errors[0], nodeid=nodeid)
    return _format_multiple_errors(errors, nodeid=nodeid)


def _format_single_error(error: tuple[str, Exception], *, nodeid: str | None) -> str:
    """Render a message when exactly one teardown stage failed.

    Parameters
    ----------
    error : tuple[str, Exception]
        Stage label and captured exception.
    nodeid : str or None
        Pytest node identifier to include when available.

    Returns
    -------
    str
        Formatted single-error message.
    """
    stage, err = error
    if stage == "cleanup":
        base = "cmd_mox fixture cleanup failed"
        if nodeid:
            base += f" for {nodeid}"
        return f"{base}: {type(err).__name__}: {err}"
    base = f"cmd_mox {stage}"
    if nodeid:
        base += f" for {nodeid}"
    return f"{base} {type(err).__name__}: {err}"


def _format_multiple_errors(
    errors: list[tuple[str, Exception]], *, nodeid: str | None
) -> str:
    """Render a combined error message for multiple teardown failures.

    Parameters
    ----------
    errors : list[tuple[str, Exception]]
        Stage-labelled teardown errors.
    nodeid : str or None
        Pytest node identifier to include when available.

    Returns
    -------
    str
        Formatted aggregate message.
    """
    parts: list[str] = []
    for stage, err in errors:
        if stage == "cleanup" and nodeid:
            parts.append(f"{stage} for {nodeid} {type(err).__name__}: {err}")
        else:
            parts.append(f"{stage} {type(err).__name__}: {err}")
    joined = "; ".join(parts)
    if nodeid:
        return f"cmd_mox teardown failure for {nodeid}: {joined}"
    return f"cmd_mox teardown failure: {joined}"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register command-line and ini options for the plugin.

    Parameters
    ----------
    parser : pytest.Parser
        Parser receiving the cmd-mox options.
    """
    group = parser.getgroup("cmd_mox")
    group.addoption(
        "--cmd-mox-auto-lifecycle",
        action="store_true",
        dest="cmd_mox_auto_lifecycle",
        default=None,
        help=(
            "Enable automatic replay() before yielding the cmd_mox fixture and "
            "verify() during teardown. Overrides the pytest.ini setting."
        ),
    )
    group.addoption(
        "--no-cmd-mox-auto-lifecycle",
        action="store_false",
        dest="cmd_mox_auto_lifecycle",
        default=None,
        help=(
            "Disable automatic replay()/verify() around the cmd_mox fixture. "
            "Overrides the pytest.ini setting."
        ),
    )
    parser.addini(
        "cmd_mox_auto_lifecycle",
        (
            "Automatically call replay() before yielding the cmd_mox fixture "
            "and verify() during teardown."
        ),
        type="bool",
        default=True,
    )
    group.addoption(
        "--cmd-mox-fail-fast",
        action="store_true",
        dest="cmd_mox_fail_fast",
        default=None,
        help=(
            "Answer a mock call that cannot match its expectation with a "
            "failure response. Overrides the pytest.ini setting."
        ),
    )
    group.addoption(
        "--no-cmd-mox-fail-fast",
        action="store_false",
        dest="cmd_mox_fail_fast",
        default=None,
        help=(
            "Answer mock calls normally even when they cannot match, deferring "
            "the failure to verify(). Overrides the pytest.ini setting."
        ),
    )
    parser.addini(
        "cmd_mox_fail_fast",
        (
            "Answer a mock call that cannot match its expectation with a "
            "failure response instead of deferring the failure to verify()."
        ),
        type="bool",
        default=False,
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register plugin-specific markers.

    Parameters
    ----------
    config : pytest.Config
        Configuration receiving the marker declaration.
    """
    config.addinivalue_line(
        "markers",
        (
            "cmd_mox(auto_lifecycle: bool, fail_fast: bool): "
            "override automatic replay()/verify() behaviour or fail-fast mock "
            "mismatch handling for a single test. Omitted arguments inherit "
            "the command-line or ini setting."
        ),
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[typ.Any]
) -> cabc.Generator[None, None, None]:
    """Record whether the test body failed for later teardown decisions.

    Parameters
    ----------
    item : pytest.Item
        Test item whose call-stage status is being recorded.
    call : pytest.CallInfo
        Call information supplied by pytest; the wrapper obtains the final
        report from the yielded outcome and reads any call-stage exception.

    Yields
    ------
    None
        Control while pytest executes the wrapped reporting hook.
    """
    outcome = yield
    rep = typ.cast("typ.Any", outcome).get_result()
    if rep.when == "call":
        item.stash[STASH_CALL_FAILED] = rep.failed
        if rep.failed and call.excinfo is not None:
            item.stash[STASH_CALL_EXCEPTION] = call.excinfo.value


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> cabc.Generator[None, None, None]:
    """Record call-stage interrupts before pytest finalizes yield fixtures.

    Parameters
    ----------
    item : pytest.Item
        Test item whose call-stage interruption is being recorded.

    Yields
    ------
    None
        Control until pytest supplies the test call outcome.
    """
    outcome = yield
    excinfo = typ.cast("typ.Any", outcome).excinfo
    if excinfo is not None:
        err = excinfo[1]
        match err:
            case KeyboardInterrupt() | SystemExit():
                # Ordinary call failures stay under Pluggy's control.
                item.stash[STASH_CALL_FAILED] = True
                item.stash[STASH_CALL_EXCEPTION] = err


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> cabc.Generator[None, None, None]:
    """Release call-stage failure state after fixture teardown.

    Parameters
    ----------
    item : pytest.Item
        Test item whose teardown is completing.
    nextitem : pytest.Item or None
        Next item pytest will run, supplied by the hook signature.

    Yields
    ------
    None
        Control while pytest finalizes the item's fixtures.
    """
    del nextitem
    try:
        yield
    finally:
        _release_call_failure_stash(item)


class _CmdMoxManager:
    """Encapsulate cmd_mox lifecycle decisions for the pytest fixture."""

    def __init__(self, request: pytest.FixtureRequest) -> None:
        """Build the fixture manager with its own CmdMox and worker environment."""
        self.request = request
        self.config = request.config
        node = getattr(request, "node", None)
        self._nodeid = getattr(node, "nodeid", "<cmd_mox item>")
        flags = resolve_flags(request)
        self._auto_lifecycle = flags.auto_lifecycle
        self.mox = CmdMox(
            verify_on_exit=False,
            environment=EnvironmentManager(prefix=_build_worker_prefix(self.config)),
            lifecycle_hint=(_AUTO_LIFECYCLE_HINT if self._auto_lifecycle else None),
            fail_fast=flags.fail_fast,
        )
        # CmdMox wires its command runner to the provided environment during
        # initialisation, so injecting the worker-scoped manager here ensures the
        # replay lifecycle observes the correct PATH mutations once entered.
        self._entered = False
        self._exit_stack: contextlib.ExitStack | None = None

    @property
    def auto_lifecycle(self) -> bool:
        """Whether replay and verification should run automatically.

        Returns
        -------
        bool
            ``True`` when the fixture manages the replay lifecycle.
        """
        return self._auto_lifecycle

    @property
    def entered(self) -> bool:
        """Whether :meth:`enter` has successfully entered.

        Returns
        -------
        bool
            ``True`` after the controller context is active.
        """
        return self._entered

    def enter(self) -> None:
        """Enter the controller context and replay if configured."""
        stack = contextlib.ExitStack()
        stack.enter_context(self.mox)
        self._exit_stack = stack
        self._entered = True
        if self._auto_lifecycle:
            self.mox.replay()

    def exit(
        self,
        *,
        body_failed: bool,
        body_exception: BaseException | None = None,
    ) -> None:
        """Verify (when appropriate) and tear down the controller.

        Parameters
        ----------
        body_failed : bool
            Whether setup or the test body already reported a failure.
        body_exception : BaseException or None
            Exception thrown through the fixture or recorded for the call stage,
            when available. Teardown annotates it if verification is suppressed.
        """
        if not self._entered:
            self._consume_call_failure()
            return

        effective_body_failed, effective_body_exception = (
            self._determine_effective_failure(
                body_failed=body_failed,
                body_exception=body_exception,
            )
        )

        verify_error, exit_error = self._run_teardown_operations()
        self._entered = False

        if verify_error is None and exit_error is None:
            return

        if self._should_suppress_errors(
            verify_error, exit_error, effective_body_failed=effective_body_failed
        ):
            if verify_error is not None and effective_body_exception is not None:
                add_verification_failure_note(effective_body_exception, verify_error)
            return

        self._handle_teardown_errors(verify_error, exit_error)

    def _determine_effective_failure(
        self,
        *,
        body_failed: bool,
        body_exception: BaseException | None,
    ) -> tuple[bool, BaseException | None]:
        """Return whether a failure preceded teardown and its exception.

        Parameters
        ----------
        body_failed : bool
            Whether fixture setup or test execution raised an exception.
        body_exception : BaseException or None
            Exception thrown through the fixture, when one was captured.

        Returns
        -------
        tuple[bool, BaseException or None]
            Whether the body or call stage failed, and the exception to
            annotate. The fixture exception takes precedence because it is the
            object that will propagate.
        """
        call_failed, call_exception = self._consume_call_failure()
        effective_exception = (
            body_exception if body_exception is not None else call_exception
        )
        return body_failed or call_failed, effective_exception

    def _consume_call_failure(self) -> tuple[bool, BaseException | None]:
        """Read and clear the call-stage failure stash entries.

        Returns
        -------
        tuple[bool, BaseException or None]
            Whether the call stage failed and the associated exception, when
            pytest recorded one.
        """
        stash = self.request.node.stash
        call_failed = False
        call_exception: BaseException | None = None
        if STASH_CALL_FAILED in stash:
            call_failed = bool(stash[STASH_CALL_FAILED])
            del stash[STASH_CALL_FAILED]
        if STASH_CALL_EXCEPTION in stash:
            call_exception = stash[STASH_CALL_EXCEPTION]
            del stash[STASH_CALL_EXCEPTION]
        return call_failed, call_exception

    def _run_teardown_operations(self) -> tuple[Exception | None, Exception | None]:
        """Execute verification and cleanup, returning captured errors.

        Returns
        -------
        tuple[Exception | None, Exception | None]
            Verification and cleanup errors, respectively.
        """
        verify_error = self._verify_if_needed()
        exit_error = self._close_controller()
        return verify_error, exit_error

    @staticmethod
    def _should_suppress_errors(
        verify_error: Exception | None,
        exit_error: Exception | None,
        *,
        effective_body_failed: bool,
    ) -> bool:
        """Return whether teardown errors should be suppressed.

        Parameters
        ----------
        verify_error, exit_error : Exception or None
            Errors captured during teardown stages.
        effective_body_failed : bool
            Whether the test body or call phase failed.

        Returns
        -------
        bool
            ``True`` when preserving an earlier body failure is preferable.
        """
        # Suppress verification errors when the test already failed and cleanup
        # succeeded. This preserves the original assertion failure while still
        # recording verification details as a teardown section.
        return verify_error is not None and exit_error is None and effective_body_failed

    def _handle_teardown_errors(
        self, verify_error: Exception | None, exit_error: Exception | None
    ) -> None:
        """Aggregate teardown errors and fail the test."""
        errors = _aggregate_teardown_errors(verify_error, exit_error)
        add_section = getattr(self.request.node, "add_report_section", None)
        if callable(add_section):
            for stage, err in errors:
                if stage == "verification":
                    # Verification failures already register a section when they
                    # occur so suppressed errors remain visible without
                    # duplicating entries here.
                    continue
                add_section(
                    "teardown",
                    f"cmd_mox {stage}",
                    f"{type(err).__name__}: {err}",
                )
        message = _format_teardown_failure(errors, nodeid=self._nodeid)
        pytest.fail(message)

    def _verify_if_needed(self) -> Exception | None:
        """Run :meth:`CmdMox.verify` when auto lifecycle is active.

        Returns
        -------
        Exception or None
            Captured verification error, if verification failed.
        """
        if not self._auto_lifecycle or self.mox.phase is not Phase.REPLAY:
            return None
        try:
            self.mox.verify()
        except Exception as err:
            logger.exception("cmd_mox verification failed for %s", self._nodeid)
            self._add_verification_section(err)
            return err
        return None

    def _close_controller(self) -> Exception | None:
        """Close the controller's exit stack and capture cleanup failures.

        Returns
        -------
        Exception or None
            Captured cleanup error, if controller teardown failed.
        """
        stack, self._exit_stack = self._exit_stack, None
        if stack is None:
            return None
        try:
            stack.close()
        except Exception as err:
            logger.exception(
                "Error during cmd_mox fixture cleanup for %s", self._nodeid
            )
            return err
        return None

    def _add_verification_section(self, err: Exception) -> None:
        """Record verification errors as a teardown report section."""
        add_section = getattr(self.request.node, "add_report_section", None)
        if callable(add_section):
            add_section(
                "teardown",
                "cmd_mox verification",
                f"{type(err).__name__}: {err}",
            )


@pytest.fixture
def cmd_mox(request: pytest.FixtureRequest) -> cabc.Generator[CmdMox, None, None]:
    """Provide a :class:`CmdMox` instance with its environment active.

    Parameters
    ----------
    request : pytest.FixtureRequest
        Request for the fixture, including marker and parameter overrides.

    Yields
    ------
    CmdMox
        Controller configured for the current test.
    """
    skip_if_unsupported()

    manager = _CmdMoxManager(request)
    body_failed = False
    body_exception: BaseException | None = None
    try:
        try:
            manager.enter()
        except BaseException as err:
            # KeyboardInterrupt and xdist worker SystemExit must set body_failed
            # before they propagate; this observer immediately re-raises.
            body_failed = True
            body_exception = err
            logger.exception("Error during cmd_mox fixture setup or test execution")
            raise

        try:
            yield manager.mox
        except BaseException as err:
            # KeyboardInterrupt and xdist worker SystemExit must set body_failed
            # before they propagate; this observer immediately re-raises.
            body_failed = True
            body_exception = err
            logger.debug(
                "Error during cmd_mox fixture setup or test execution",
                exc_info=True,
            )
            raise
    finally:
        manager.exit(body_failed=body_failed, body_exception=body_exception)
