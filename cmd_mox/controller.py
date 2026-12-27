"""CmdMox controller and related helpers.

``CmdMox`` implements the record-replay-verify lifecycle. On exit,
``_should_auto_verify()`` decides whether verification applies, and the void
``_auto_verify(exc)`` runs it. When a body exception is already propagating,
the verification failure is attached as a note when the exception type accepts
notes, and logged at ``WARNING`` by the ``cmd_mox.controller`` logger;
otherwise it is re-raised.
"""

from __future__ import annotations

import logging
import threading
import typing as typ
from collections import deque
from pathlib import Path

from . import _lifecycle_checks, _path_utils
from ._controller_dispatch import Phase, _DispatchRuntime
from ._controller_verification import _VerificationRuntime
from ._mock_rejection import RejectionLedger
from .command_runner import CommandRunner
from .environment import EnvironmentManager
from .errors import (
    ExpectationConfigurationError,
    MissingEnvironmentError,
    add_verification_failure_note,
)
from .ipc import (
    CallbackIPCServer,
    CallbackNamedPipeServer,
    server_class_for,
    transport_for_host,
)
from .passthrough import PassthroughCoordinator
from .shimgen import create_shims, ensure_shim, validate_command_uniqueness
from .test_doubles import CommandDouble, DoubleKind

if typ.TYPE_CHECKING:
    import types

    from .expectations import Expectation
    from .ipc import Invocation

logger = logging.getLogger(__name__)


class CmdMox(_DispatchRuntime, _VerificationRuntime):
    r"""Central orchestrator implementing the record-replay-verify lifecycle.

    Declare doubles with :meth:`stub`, :meth:`mock`, and :meth:`spy`, start
    answering calls with :meth:`replay`, then check what ran with
    :meth:`verify`. Constructor options are documented on :meth:`__init__`.

    Attributes
    ----------
    environment : EnvironmentManager
        Manager that prepares the shim directory, ``PATH``, and IPC
        environment variables.
    journal : collections.deque of Invocation
        Live diagnostic record of completed calls, oldest first. It is cleared
        when :meth:`replay` starts and bounded when ``max_journal_entries`` is
        set. Verification keeps its own record, so the bound never weakens a
        check.
    phase : Phase
        Current lifecycle phase: record, replay, or verify.
    stubs : dict[str, CommandDouble]
        Registered stubs keyed by command name. Each access returns a new
        dictionary.
    mocks : dict[str, CommandDouble]
        Registered mocks keyed by command name. Each access returns a new
        dictionary.
    spies : dict[str, CommandDouble]
        Registered spies keyed by command name. Each access returns a new
        dictionary.

    Examples
    --------
    Leaving the block verifies by default:

    >>> import shutil
    >>> import subprocess
    >>> with CmdMox() as mox:
    ...     _ = mox.mock("git").with_args("status").returns(stdout="clean\n")
    ...     mox.replay()
    ...     result = subprocess.run(
    ...         [shutil.which("git"), "status"],
    ...         capture_output=True,
    ...         text=True,
    ...         stdin=subprocess.DEVNULL,
    ...         check=True,
    ...     )
    >>> result.stdout
    'clean\n'

    Construct with ``verify_on_exit=False`` and call :meth:`verify` yourself
    when the test needs to inspect a failure instead.
    """

    # These keyword-only options form one cohesive public API; grouping them
    # into an options object would fragment every caller's construction site.
    # @codescene(disable:"Excess Number of Function Arguments") 2026-11-12
    def __init__(  # ruff: ignore[too-many-parameters] - cohesive keyword-only options; splitting them would fragment the public constructor
        self,
        *,
        verify_on_exit: bool = True,
        max_journal_entries: int | None = None,
        environment: EnvironmentManager | None = None,
        lifecycle_hint: str | None = None,
        fail_fast: bool = False,
    ) -> None:
        """Create a new controller.

        Parameters
        ----------
        verify_on_exit:
            When ``True`` (the default), :meth:`__exit__` will automatically
            call :meth:`verify`. This catches missed verifications and ensures
            the environment is restored. Disable for explicit control.
        max_journal_entries:
            Maximum number of invocations retained in the public diagnostic
            ``journal``; when ``None`` the journal is unbounded. Verification
            uses a separate internal record, so eviction never weakens it.
            Unordered stub calls are not retained by a bounded controller, so
            ``in_order()`` must be applied before a stub's first call.
        environment:
            Optional :class:`EnvironmentManager` instance used to prepare shim and
            PATH state. When omitted a fresh manager is created automatically.
        lifecycle_hint:
            Optional text appended to lifecycle errors when a phase transition
            is invalid.
        fail_fast:
            When ``True``, a mock call that definitely cannot match its
            expectation is answered with exit status ``1`` and a
            ``No mock expectation matches: ...`` diagnostic instead of the
            configured response. Predicate, environment, count, and ordering
            checks still happen during :meth:`verify`, which also reports the
            rejected call. Defaults to ``False`` to preserve deferred reporting.

        Raises
        ------
        ValueError
            If ``max_journal_entries`` is not positive.
        """
        self.environment = (
            environment if environment is not None else EnvironmentManager()
        )
        self._server: CallbackIPCServer | CallbackNamedPipeServer | None = None
        self._runner = CommandRunner(self.environment)
        self._entered = False
        self._phase = Phase.RECORD
        self._lifecycle_hint = lifecycle_hint
        self._passthrough_coordinator = PassthroughCoordinator()

        if max_journal_entries is not None and max_journal_entries <= 0:
            msg = "max_journal_entries must be positive"
            raise ValueError(msg)

        self._verify_on_exit = verify_on_exit
        self._max_journal_entries = max_journal_entries
        self._fail_fast = fail_fast

        self._doubles: dict[str, CommandDouble] = {}
        self.journal: deque[Invocation] = deque(maxlen=max_journal_entries)
        self._verification_log: list[Invocation] = []
        self._verification_doubles: list[CommandDouble | None] = []
        self._history_lock = threading.Lock()
        self._rejections = RejectionLedger()
        self._commands: set[str] = set()
        # Stub commands whose completed calls a bounded journal did not retain.
        self._discarded_stub_calls: set[str] = set()

    # ------------------------------------------------------------------
    # Double accessors
    # ------------------------------------------------------------------
    def _doubles_of_kind(self, kind: DoubleKind) -> dict[str, CommandDouble]:
        """Return a new mapping of the doubles whose kind is *kind*."""
        return {name: dbl for name, dbl in self._doubles.items() if dbl.kind is kind}

    @property
    def stubs(self) -> dict[str, CommandDouble]:
        """All registered stub doubles.

        Returns
        -------
        dict[str, CommandDouble]
            Registered command doubles whose kind is ``STUB``.
        """
        return self._doubles_of_kind(DoubleKind.STUB)

    @property
    def mocks(self) -> dict[str, CommandDouble]:
        """All registered mock doubles.

        Returns
        -------
        dict[str, CommandDouble]
            Registered command doubles whose kind is ``MOCK``.
        """
        return self._doubles_of_kind(DoubleKind.MOCK)

    @property
    def spies(self) -> dict[str, CommandDouble]:
        """All registered spy doubles.

        Returns
        -------
        dict[str, CommandDouble]
            Registered command doubles whose kind is ``SPY``.
        """
        return self._doubles_of_kind(DoubleKind.SPY)

    # ------------------------------------------------------------------
    # Lifecycle state
    # ------------------------------------------------------------------
    @property
    def phase(self) -> Phase:
        """The controller's current lifecycle phase.

        Returns
        -------
        Phase
            The controller's current lifecycle state.
        """
        return self._phase

    # ------------------------------------------------------------------
    # Context manager protocol
    # ------------------------------------------------------------------
    def __enter__(self) -> CmdMox:
        """Enter context, applying environment changes.

        Returns
        -------
        CmdMox
            This controller instance.

        Raises
        ------
        RuntimeError
            If the environment cannot be entered in the current state.
        """
        try:
            self.environment.__enter__()
        except RuntimeError:
            self._entered = False
            raise

        self._entered = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        """Exit context, optionally verifying and cleaning up."""
        if self._should_auto_verify():
            # Early return is safe: verify() handles server shutdown and
            # environment cleanup.
            self._auto_verify(exc)
            return
        if self._server is not None:
            try:
                self._server.stop()
            finally:
                self._server = None
        if self._entered:
            self.environment.__exit__(exc_type, exc, tb)
            self._entered = False

    def _should_auto_verify(self) -> bool:
        """Return whether exiting the context should run verification."""
        return self._verify_on_exit and self._phase is Phase.REPLAY

    def _auto_verify(self, exc: BaseException | None) -> None:
        """Run verification, re-raising unless *exc* is already propagating."""
        verify_error: Exception | None = None
        try:
            self.verify()
        except Exception as err:  # ruff: ignore[catch-exception-or-base-exception] - user verifiers may raise anything; defer it so teardown still completes
            verify_error = err
        if verify_error is None:
            return
        if exc is None:
            raise verify_error
        add_verification_failure_note(exc, verify_error)
        logger.warning(
            "cmd-mox verification also failed: %s",
            verify_error,
            exc_info=verify_error,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def register_command(self, name: str) -> None:
        """Register *name* and ensure a shim exists during :meth:`replay`.

        The command name is recorded for future replay transitions. When the
        controller is already in :class:`Phase.REPLAY` and the environment has
        been entered (``env.shim_dir`` is populated), the shim is created
        immediately so late-registered doubles work without restarting the IPC
        server. Healthy shims are left untouched: an intact POSIX symlink, or a
        Windows launcher matching cmd-mox's own bytes. Broken symlinks are
        repaired, while any other entry at the launcher path raises
        :class:`FileExistsError`. Subsequent :meth:`_start_ipc_server` calls
        re-sync every shim so repeated registrations remain idempotent.
        A failed late registration removes the name it added, so the same
        command can be registered again after the underlying problem is fixed.

        Parameters
        ----------
        name : str
            Command name to register. Late registration during replay also
            requires a safe command filename; see
            :func:`cmd_mox.shimgen.ensure_shim`.

        Raises
        ------
        ValueError
            If *name* differs only by case from an already registered command
            on Windows, or if late registration during replay supplies a name
            that is not a safe command filename.
        OSError
            If late registration during replay cannot create the shim, for
            example because the shim template is missing, permission is
            denied, an unreadable launcher is found, or a foreign entry
            occupies the shim path. This includes :class:`FileExistsError` and
            :class:`cmd_mox.shim_health.ShimInspectionError`.
        FileExistsError
            If late registration during replay finds a foreign entry at the
            shim path. It is listed separately from :class:`OSError` for
            callers that distinguish the collision.
        """  # ruff: ignore[extraneous-docstring-exception] - the uniqueness validator and ensure_shim raise these caller-visible failures
        self._validate_command_registration(name)
        was_registered = name in self._commands
        self._commands.add(name)
        try:
            self._ensure_shim_during_replay(name)
        except BaseException:
            if not was_registered:
                self._commands.discard(name)
            raise

    def _validate_command_registration(self, name: str) -> None:
        """Reject *name* when it collides by case with a registered command."""
        validate_command_uniqueness(
            [*self._commands | {name}], is_windows=_path_utils.IS_WINDOWS
        )

    def _ensure_shim_during_replay(self, name: str) -> None:
        """Create a shim when replay is active and shims are writable.

        Errors from :func:`cmd_mox.shimgen.ensure_shim` propagate unchanged.
        """
        shim_dir = self.environment.shim_dir
        if self._phase is not Phase.REPLAY or shim_dir is None:
            return
        ensure_shim(Path(shim_dir), name)

    def _start_ipc_server(self) -> None:
        """Prepare shims and launch the IPC server.

        Raises
        ------
        MissingEnvironmentError
            If the environment manager has not been initialised.
        """
        with self._history_lock:
            self.journal.clear()
            self._verification_log.clear()
            self._verification_doubles.clear()
            self._discarded_stub_calls.clear()
        self._rejections.clear()
        self._passthrough_coordinator.reset()
        self._commands = self._registered_commands() | self._commands
        if not self._entered and not _lifecycle_checks.is_environment_initialized(
            self.environment
        ):
            msg = "Environment manager not initialised"
            raise MissingEnvironmentError(msg)
        shim_dir, socket_path = _lifecycle_checks.validate_replay_environment(
            self.environment
        )
        create_shims(shim_dir, self._commands)
        transport = self.environment.ipc_transport or transport_for_host()
        server_factory = server_class_for(transport)
        self._server = server_factory(
            socket_path,
            self._handle_invocation,
            self._handle_passthrough_result,
            environment_exporter=self.environment.export_ipc_environment,
        )
        self._server.start()

    def _get_double(self, command_name: str, kind: DoubleKind) -> CommandDouble:
        """Return or create the double for *command_name*, rejecting kind changes."""
        dbl = self._doubles.get(command_name)
        if dbl is None:
            dbl = CommandDouble(command_name, self, kind)
            # Publish first so an invocation racing shim creation resolves.
            self._doubles[command_name] = dbl
            try:
                self.register_command(command_name)
            except BaseException:
                self._doubles.pop(command_name, None)
                raise
        elif dbl.kind is not kind:
            msg = (
                f"{command_name!r} already registered as {dbl.kind}; "
                f"cannot register as {kind}"
            )
            raise ValueError(msg)
        return dbl

    # The three factories share one contract shape by design; only the
    # DoubleKind differs. Parallel docstrings help readers compare them, so the
    # structural similarity is intentional.
    # @codescene(disable:"Code Duplication") 2026-12-11
    def stub(self, command_name: str) -> CommandDouble:
        """Create or retrieve a stub for *command_name*.

        Parameters
        ----------
        command_name : str
            Name of the command to double. Registration constraints are
            described on :meth:`register_command`.

        Returns
        -------
        CommandDouble
            The registered stub double.

        Raises
        ------
        ValueError
            If *command_name* is already registered as a different kind.
            Registration failures from :meth:`register_command`, such as a
            case-insensitive name collision on Windows, propagate unchanged.
        OSError
            If late registration during :class:`Phase.REPLAY` cannot create
            the shim. See :meth:`register_command`.
        FileExistsError
            If late registration during :class:`Phase.REPLAY` finds a foreign
            entry at the shim path. See :meth:`register_command`.
        """  # ruff: ignore[extraneous-docstring-exception] - _get_double raises the kind change, and register_command raises the delegated failures
        return self._get_double(command_name, DoubleKind.STUB)

    def mock(self, command_name: str) -> CommandDouble:
        """Create or retrieve a mock for *command_name*.

        Parameters
        ----------
        command_name : str
            Name of the command to double. Registration constraints are
            described on :meth:`register_command`.

        Returns
        -------
        CommandDouble
            The registered mock double.

        Raises
        ------
        ValueError
            If *command_name* is already registered as a different kind.
            Registration failures from :meth:`register_command`, such as a
            case-insensitive name collision on Windows, propagate unchanged.
        OSError
            If late registration during :class:`Phase.REPLAY` cannot create
            the shim. See :meth:`register_command`.
        FileExistsError
            If late registration during :class:`Phase.REPLAY` finds a foreign
            entry at the shim path. See :meth:`register_command`.
        """  # ruff: ignore[extraneous-docstring-exception] - _get_double raises the kind change, and register_command raises the delegated failures
        return self._get_double(command_name, DoubleKind.MOCK)

    def spy(self, command_name: str) -> CommandDouble:
        """Create or retrieve a spy for *command_name*.

        Parameters
        ----------
        command_name : str
            Name of the command to double. Registration constraints are
            described on :meth:`register_command`.

        Returns
        -------
        CommandDouble
            The registered spy double.

        Raises
        ------
        ValueError
            If *command_name* is already registered as a different kind.
            Registration failures from :meth:`register_command`, such as a
            case-insensitive name collision on Windows, propagate unchanged.
        OSError
            If late registration during :class:`Phase.REPLAY` cannot create
            the shim. See :meth:`register_command`.
        FileExistsError
            If late registration during :class:`Phase.REPLAY` finds a foreign
            entry at the shim path. See :meth:`register_command`.
        """  # ruff: ignore[extraneous-docstring-exception] - _get_double raises the kind change, and register_command raises the delegated failures
        return self._get_double(command_name, DoubleKind.SPY)

    def replay(self) -> None:
        """Transition to replay mode and start the IPC server.

        Calling :meth:`replay` while the context is entered and the
        controller is already in :class:`Phase.REPLAY` is a no-op so
        helpers can safely guard replay transitions without extra phase
        checks.  If the context has been exited (e.g. via
        ``verify_on_exit=False``) the call falls through to the normal
        precondition checks and raises :class:`LifecycleError`.

        Raises
        ------
        LifecycleError
            If the controller is not in :class:`Phase.RECORD` or the context
            has not been entered.
        MissingEnvironmentError
            If the shim directory or socket path is unavailable.
        ValueError
            If a command name is invalid or two names collide by case on
            Windows while shims are created.
        OSError
            If shim creation or binding the IPC endpoint fails.
        """  # ruff: ignore[extraneous-docstring-exception] - _check_replay_preconditions and _start_ipc_server raise these caller-visible failures
        if self._phase is Phase.REPLAY and self._entered:
            logger.debug("replay() called while already in REPLAY phase; ignoring")
            return
        self._check_replay_preconditions()
        try:
            self._start_ipc_server()
        except BaseException:
            # Clean up before re-raising so callers see the original failure.
            self._cleanup_after_replay_error()
            raise
        self._phase = Phase.REPLAY

    def verify(self) -> None:
        """Stop the server, check recorded calls, and leave replay mode.

        Verification is valid only while the controller is in
        :class:`Phase.REPLAY` and the replay environment is available. It
        compares the calls reported by the shims with the registered doubles,
        then stops the IPC server, restores the environment, moves the
        controller to :class:`Phase.VERIFY`, and persists recording fixtures.
        A fixture-persistence failure leaves the controller in
        :class:`Phase.VERIFY`.

        Raises
        ------
        LifecycleError
            If the controller is not in :class:`Phase.REPLAY`, including a
            second call after a successful verification.
        MissingEnvironmentError
            If the shim directory or socket path is no longer available.
        UnexpectedCommandError
            If a call has no registered double, does not match its double's
            expectation, exceeds the required count of a mock or
            count-checked spy, breaks the ordered sequence, or was rejected
            by fail-fast mode.
        UnfulfilledExpectationError
            If an ordered sequence received fewer calls than it requires, or
            a count-checked double received fewer calls than its configured
            count.
        VerificationError
            If a spy's attached replay fixture still holds a recording that no
            call consumed.
        OSError
            If a recording session cannot persist its fixture. The atomic
            writer raises ``AtomicWriteError``, an ``OSError`` subclass.
        ValueError
            If a recording session's fixture path names no file, for example
            ``Path("/")``. An existing named directory instead reaches the
            atomic writer and raises ``AtomicWriteError``.
        RuntimeError
            If teardown cannot remove the temporary shim directory. The
            message lists the failures and chains the first ``OSError``.
        ExpectationConfigurationError
            If an ordered stub was marked ``in_order()`` only after a bounded
            journal discarded its calls.

        Notes
        -----
        Checks run in a fixed order: unexpected or mismatched calls, the
        ordered sequence, counts for mocks and explicitly counted spies, then
        replay-fixture consumption. The first failure wins and later checks do
        not run.

        Teardown always follows the checks, even when one fails. The IPC
        server stops first, the environment is restored next, and the
        controller moves to :class:`Phase.VERIFY`; recording sessions then
        persist their fixtures in double registration order, and the first
        session that fails stops later sessions from saving. A persistence
        failure therefore leaves the controller in :class:`Phase.VERIFY`
        rather than returning it to replay. Both finalizer helpers are
        attempted even when the first raises, and the first finalizer error is
        re-raised in place of a check failure, as Python raises the exception
        from the ``finally`` block. If ``self._server.stop()`` raises, the
        server reference is cleared but environment restoration is skipped,
        because that call never returns. Precondition failures happen before
        any teardown.

        Mocks are always count-checked. A spy is count-checked only after an
        explicit :meth:`CommandDouble.times_called` call, and an ordered stub
        takes part in ordered verification without being count-checked.
        """  # ruff: ignore[extraneous-docstring-exception] - every check delegates its raise to a verifier or finalizer helper
        self._check_verify_preconditions()
        try:
            self._run_verifiers()
        finally:
            self._finalize_after_verify()

    def _finalize_after_verify(self) -> None:
        """Run both verification finalizers and re-raise the first failure.

        The IPC server is quiesced before recording sessions finalise, so
        in-flight passthrough completions cannot race with the snapshot.
        """
        first_error: BaseException | None = None
        try:
            self._finalize_verification()
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - both finalizers must always run, so capture any failure and re-raise the first
            first_error = exc
        try:
            self._finalize_recording_sessions()
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - both finalizers must always run, so capture any failure and re-raise the first
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _register_order(self, expectation: Expectation) -> None:
        """Mark *expectation* ordered, rejecting unrecoverable late ordering.

        The history lock makes the flag change atomic with recording, so an
        in-flight stub call is retained when ordering is applied concurrently.

        Raises
        ------
        ExpectationConfigurationError
            If a bounded journal already discarded calls to this command.
        """
        with self._history_lock:
            if expectation.name in self._discarded_stub_calls:
                msg = (
                    f"Cannot mark {expectation.name!r} in_order() after its calls "
                    "were discarded; configure ordering before the first call or "
                    "construct the controller with max_journal_entries=None"
                )
                raise ExpectationConfigurationError(msg)
            expectation.in_order()

    def _cleanup_after_replay_error(self) -> None:
        """Stop the server and restore the environment after failure."""
        self.__exit__(None, None, None)

    def _finalize_verification(self) -> None:
        """Stop the server, clean up the environment, and update phase."""
        verify_on_exit = self._verify_on_exit
        self._verify_on_exit = False
        try:
            self.__exit__(None, None, None)
        finally:
            self._verify_on_exit = verify_on_exit

        self._phase = Phase.VERIFY
