"""Invocation dispatch helpers for the CmdMox controller.

The public controller lives in :mod:`cmd_mox.controller`. Dispatch is split
out so that module stays within the repository's module-size ceiling; nothing
here is part of the public API.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import os
import typing as typ

from . import _diagnostic_format
from ._mock_rejection import rejection_response
from .errors import UnexpectedCommandError
from .passthrough import PassthroughConfig
from .response_policy import (
    ResponseStrategy,
    apply_expectation_env,
    select_response_strategy,
)
from .response_strategy import (
    default_response,
    execute_handler,
    finalize_response_env,
)
from .test_doubles import DoubleKind

if typ.TYPE_CHECKING:
    import threading
    from collections import deque

    from ._mock_rejection import RejectionLedger
    from .command_runner import CommandRunner
    from .environment import EnvironmentManager
    from .ipc import Invocation, PassthroughResult, Response
    from .passthrough import PassthroughCoordinator
    from .record.replay import ReplaySession
    from .test_doubles import CommandDouble


class _Unset:
    """Sentinel marking an omitted dispatch double."""


_UNSET = _Unset()


class Phase(enum.StrEnum):
    """Lifecycle phases for :class:`cmd_mox.controller.CmdMox`."""

    RECORD = "RECORD"
    REPLAY = "REPLAY"
    VERIFY = "VERIFY"


class _DispatchRuntime:
    """Private dispatch mechanics inherited by :class:`CmdMox`.

    The annotations below describe state created by the controller's
    constructor; this class declares them so the helpers type-check without
    duplicating the public attribute documentation.
    """

    environment: EnvironmentManager
    journal: deque[Invocation]
    _runner: CommandRunner
    _fail_fast: bool
    _max_journal_entries: int | None
    _doubles: dict[str, CommandDouble]
    _verification_log: list[Invocation]
    _verification_doubles: list[CommandDouble | None]
    _history_lock: threading.Lock
    _rejections: RejectionLedger
    _passthrough_coordinator: PassthroughCoordinator
    _discarded_stub_calls: set[str]

    def _registered_commands(self) -> set[str]:
        """Return the names of every registered double."""
        return set(self._doubles)

    def _response_for_regular(
        self,
        double: CommandDouble,
        invocation: Invocation,
        overrides: dict[str, str] | None = None,
    ) -> Response:
        """Handle a non-passthrough invocation, honouring fail-fast rejection.

        Returns
        -------
        Response
            The handler response, or a failure response for a rejected call.
        """
        if self._fail_fast and double.kind is DoubleKind.MOCK:
            reason = double.expectation.definite_mismatch_reason(invocation)
            if reason is not None:
                return self._reject_mock_invocation(double, invocation, reason)
        applied_overrides = (
            apply_expectation_env(double, invocation)
            if overrides is None
            else overrides
        )
        resp = execute_handler(double, invocation)
        finalize_response_env(resp, applied_overrides)
        double.record_invocation(invocation)
        return resp

    def _reject_mock_invocation(
        self, double: CommandDouble, invocation: Invocation, reason: str
    ) -> Response:
        """Answer a mismatched mock call with a redacted failure response.

        The call is recorded for verification, but the handler is not run.

        Returns
        -------
        Response
            The failure response sent to the caller.
        """
        double.record_invocation(invocation)
        self._rejections.record(double, invocation, reason)
        safe_args = double.expectation.redacted_arguments(invocation.args)
        return rejection_response(invocation, reason, safe_args=safe_args)

    def _response_for_replay(
        self, double: CommandDouble, invocation: Invocation
    ) -> Response:
        """Handle a replay-backed invocation before normal spy behaviour.

        Returns
        -------
        Response
            The matched fixture response, or the regular spy response when
            strict matching is disabled.

        Raises
        ------
        UnexpectedCommandError
            If strict matching is enabled and no recording matches.
        """
        replay_session = typ.cast("ReplaySession", double.replay_session)

        overrides = apply_expectation_env(double, invocation)

        if matched := replay_session.match(invocation):
            finalize_response_env(matched, overrides)
            double.record_invocation(invocation)
            return matched

        if replay_session.strict_matching:
            invocation_text = _diagnostic_format.format_invocation_text(invocation)
            msg = f"No fixture recording matches: {invocation_text}"
            raise UnexpectedCommandError(msg)

        return self._response_for_regular(double, invocation, overrides)

    def _resolve_response(
        self, double: CommandDouble | None, invocation: Invocation
    ) -> Response:
        """Resolve the response through the selected strategy.

        Returns
        -------
        Response
            The response produced by the selected strategy.
        """
        strategy = select_response_strategy(double)
        selected_double = typ.cast("CommandDouble", double)
        match strategy:
            case ResponseStrategy.MISSING_DOUBLE:
                return default_response(invocation)
            case ResponseStrategy.REPLAY:
                return self._response_for_replay(selected_double, invocation)
            case ResponseStrategy.PASSTHROUGH:
                return self._prepare_passthrough(selected_double, invocation)
            case ResponseStrategy.REGULAR:
                return self._response_for_regular(selected_double, invocation)
            case _:
                typ.assert_never(strategy)

    def _make_response(
        self,
        invocation: Invocation,
        double: CommandDouble | _Unset | None = _UNSET,
    ) -> Response:
        """Build the response for an invocation using the appropriate strategy."""
        if isinstance(double, _Unset):
            double = self._doubles.get(invocation.command)

        resp = self._resolve_response(double, invocation)

        invocation.apply(resp)
        return resp

    def _needs_verification_record(self, double: CommandDouble | None) -> bool:
        """Return whether verification must retain a completed call."""
        if self._max_journal_entries is None:
            return True
        if double is None or double.kind is not DoubleKind.STUB:
            return True
        return double.expectation.ordered

    def _record_completed_invocation(
        self, invocation: Invocation, double: CommandDouble | None
    ) -> None:
        """Append a completed invocation to both records under one lock."""
        snapshot = dc.replace(
            invocation, args=list(invocation.args), env=dict(invocation.env)
        )
        with self._history_lock:
            self.journal.append(invocation)
            if self._needs_verification_record(double):
                self._verification_log.append(snapshot)
                self._verification_doubles.append(double)
            else:
                self._discarded_stub_calls.add(invocation.command)

    def _handle_invocation(self, invocation: Invocation) -> Response:
        """Record *invocation* and return the configured response."""
        double = self._doubles.get(invocation.command)
        resp = self._make_response(invocation, double)
        if resp.passthrough is None:
            self._record_completed_invocation(invocation, double)
        return resp

    def _prepare_passthrough(
        self, double: CommandDouble, invocation: Invocation
    ) -> Response:
        """Record passthrough intent and return instructions for the shim."""
        overrides = apply_expectation_env(double, invocation)
        lookup_path = self.environment.original_environment.get(
            "PATH", os.environ.get("PATH", "")
        )
        # Keep overrides and lookup_path separate; the shim merges them.
        config = PassthroughConfig(
            lookup_path=lookup_path,
            timeout=self._runner.timeout,
            extra_env=overrides or None,
        )
        return self._passthrough_coordinator.prepare_request(
            double, invocation, config, expectation_env=overrides
        )

    def _handle_passthrough_result(self, result: PassthroughResult) -> Response:
        """Finalize a passthrough invocation once the shim reports results."""
        double, invocation, resp = self._passthrough_coordinator.finalize_result(result)
        double.record_invocation(invocation)
        self._record_completed_invocation(invocation, double)
        self._passthrough_coordinator.mark_recorded(invocation.invocation_id)
        return resp
