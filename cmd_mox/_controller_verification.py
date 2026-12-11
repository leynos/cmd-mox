"""Lifecycle and verification checks for the CmdMox controller.

The public controller lives in :mod:`cmd_mox.controller`. These private
helpers are split out so that module stays within the repository's
module-size ceiling.
"""

from __future__ import annotations

import typing as typ

from . import _lifecycle_checks, verifiers
from ._controller_dispatch import Phase
from .errors import LifecycleError
from .test_doubles import DoubleKind
from .verifiers import CountVerifier, OrderVerifier, UnexpectedCommandVerifier

if typ.TYPE_CHECKING:
    import threading

    from ._mock_rejection import RejectionLedger
    from .environment import EnvironmentManager
    from .ipc import Invocation
    from .passthrough import PassthroughCoordinator
    from .test_doubles import CommandDouble


class _VerificationRuntime:
    """Private verification mechanics inherited by :class:`CmdMox`.

    The annotations below describe state created by the controller's
    constructor; this class declares them so the helpers type-check without
    duplicating the public attribute documentation.
    """

    environment: EnvironmentManager
    _entered: bool
    _phase: Phase
    _lifecycle_hint: str | None
    _verification_log: list[Invocation]
    _verification_doubles: list[CommandDouble | None]
    _history_lock: threading.Lock
    _rejections: RejectionLedger
    _passthrough_coordinator: PassthroughCoordinator
    _discarded_stub_calls: set[str]
    _doubles: dict[str, CommandDouble]

    def _require_phase(self, expected: Phase, action: str) -> None:
        """Ensure we're in ``expected`` phase before executing ``action``.

        Raises
        ------
        LifecycleError
            If the controller is not in the *expected* phase.
        """
        if self._phase != expected:
            msg = (
                f"Cannot call {action}(): not in '{expected.name.lower()}' phase "
                f"(current phase: {self._phase.name.lower()})"
            )
            raise LifecycleError(
                _lifecycle_checks.append_lifecycle_hint(self._lifecycle_hint, msg)
            )

    def _require_replay_environment(self) -> None:
        """Ensure the replay environment attributes the run depends on exist."""
        _lifecycle_checks.require_env_attrs(self.environment, "shim_dir", "socket_path")

    def _check_replay_preconditions(self) -> None:
        """Validate state and environment before starting replay.

        Raises
        ------
        LifecycleError
            If the controller is not in the record phase or the context has not
            been entered.
        MissingEnvironmentError
            If the shim directory or socket path is unavailable.
        """  # ruff: ignore[docstring-extraneous-exception] - _require_replay_environment propagates this caller-visible failure.
        self._require_phase(Phase.RECORD, "replay")
        if not self._entered:
            msg = (
                "replay() called without entering context "
                f"(current phase: {self._phase.name.lower()})"
            )
            raise LifecycleError(
                _lifecycle_checks.append_lifecycle_hint(self._lifecycle_hint, msg)
            )
        self._require_replay_environment()

    def _check_verify_preconditions(self) -> None:
        """Ensure verify() is called in the correct phase."""
        self._require_phase(Phase.REPLAY, "verify")
        self._require_replay_environment()

    def _raise_first_rejected_mock_call(self) -> None:
        """Raise for the earliest call fail-fast rejected, if any."""
        if (entry := self._rejections.first()) is not None:
            verifiers.raise_rejected_mock_error(
                entry.double.expectation, entry.invocation, entry.reason
            )

    def _run_verifiers(self) -> None:
        """Execute the ordered verification checks."""
        # Mocks always count; spies join only when a setter marked it explicit.
        expectations = {
            name: double.expectation
            for name, double in self._doubles.items()
            if double.kind is DoubleKind.MOCK
            or (double.kind is DoubleKind.SPY and double.expectation.count_explicit)
        }
        # Snapshot unrecorded calls before reading the log so none are missed.
        unrecorded = self._passthrough_coordinator.unrecorded_invocations()
        with self._history_lock:
            verification_log = list(self._verification_log)
            dispatch_doubles = list(self._verification_doubles)
            discarded = set(self._discarded_stub_calls)

        # Read the rejection ledger only after the snapshot: a rejection is
        # recorded before its call enters the verification log, so anything in
        # the snapshot is visible here and gets the stdin-free fail-fast
        # diagnostic instead of the ordinary mismatch formatter.
        self._raise_first_rejected_mock_call()

        dispatched = list(zip(verification_log, dispatch_doubles, strict=True))
        inv_map = verifiers.build_count_map(
            expectations, self._doubles, dispatched, unrecorded
        )
        # Creation order is authoritative; OrderVerifier filters on the flag.
        registered_expectations = [d.expectation for d in self._doubles.values()]

        UnexpectedCommandVerifier().verify(
            verification_log, self._doubles, dispatch_doubles
        )
        OrderVerifier(registered_expectations, discarded).verify(verification_log)
        CountVerifier().verify(expectations, inv_map)
        self._verify_replay_sessions_consumed()

    def _verify_replay_sessions_consumed(self) -> None:
        """Verify attached replay sessions did not leave fixture entries unused."""
        for double in self._doubles.values():
            replay_session = double.replay_session
            if replay_session is not None:
                replay_session.verify_all_consumed()

    def _finalize_recording_sessions(self) -> None:
        """Finalize every active recording session and persist its fixture.

        Every attached session is attempted, even when an earlier one fails;
        the first failure is re-raised after the loop so later fixtures still
        persist.
        """
        first_error: BaseException | None = None
        for double in self._doubles.values():
            session = double._recording_session
            if session is None:
                continue
            try:
                session.finalize()
            except BaseException as exc:  # ruff: ignore[blind-except] - every session must be attempted, so capture any failure and re-raise the first
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
