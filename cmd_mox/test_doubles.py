"""Command double implementations."""

from __future__ import annotations

import enum
import functools
import typing as typ

from ._argument_diagnostics import render_argument_side
from .domain import format_args, mask_env_mapping
from .expectations import Expectation
from .ipc import Invocation, Response

if typ.TYPE_CHECKING:  # pragma: no cover - typing-only import
    import collections.abc as cabc
    from pathlib import Path

    from .controller import CmdMox
    from .expectations import ArgMatcher
    from .record.replay import ReplaySession
    from .record.scrubber import Scrubber
    from .record.session import RecordingSession


class DoubleKind(enum.StrEnum):
    """Kinds of command doubles supported by :class:`CommandDouble`."""

    STUB = "stub"
    MOCK = "mock"
    SPY = "spy"


# ruff: ignore[too-many-public-methods] - deliberately wide fluent stub/mock/spy
# builder API; splitting it would fragment a single cohesive DSL. Pylint's
# R0904 is the same finding, so it carries the same rationale.
# pylint: disable-next=too-many-public-methods
class CommandDouble:
    r"""Configuration for a stub, mock, or spy command.

    Doubles come from :meth:`CmdMox.stub`, :meth:`CmdMox.mock`, and
    :meth:`CmdMox.spy`. Configure them with the fluent methods, which return
    the double so calls chain.

    Attributes
    ----------
    name : str
        Command name represented by this double.
    kind : DoubleKind
        Whether this is a stub, mock, or spy.
    controller : CmdMox
        Controller that owns the double and its shim registration.
    expectation : Expectation
        Matching state for arguments, stdin, environment, count, and order.
        Prefer the fluent methods over assigning its fields.
    response : Response
        Static response configured by :meth:`returns`.
    handler : collections.abc.Callable or None
        Response generator configured by :meth:`runs`; ``None`` when the
        double answers with :attr:`response`.
    invocations : list of Invocation
        Calls recorded by mocks and spies, in order. Stubs leave it empty.
    passthrough_mode : bool
        Whether :meth:`passthrough` made this spy run the real command.

    Examples
    --------
    >>> from cmd_mox import CmdMox
    >>> mox = CmdMox()
    >>> date = mox.stub("date").with_args("+%F").returns(stdout="2026-11-18\n")
    >>> date.expectation.args
    ['+%F']
    >>> ping = mox.spy("ping")
    >>> ping.assert_not_called()

    Call :meth:`in_order` on the double, not on ``double.expectation``, when
    the controller manages the sequence: it applies the bounded-journal guard
    before changing the flag. Ordered stubs take part in ordered verification.
    """

    __slots__ = (
        "_recording_session",
        "_replay_session",
        "controller",
        "expectation",
        "handler",
        "invocations",
        "kind",
        "name",
        "passthrough_mode",
        "response",
    )

    def __init__(self, name: str, controller: CmdMox, kind: DoubleKind) -> None:
        """Create a double named *name* of *kind* that reports to *controller*."""
        self.name = name
        self.kind: DoubleKind = kind
        self.controller = controller  # CmdMox instance
        self.response = Response()
        self.handler: cabc.Callable[[Invocation], Response] | None = None
        self.invocations: list[Invocation] = []
        self.passthrough_mode = False
        self.expectation = Expectation(name)
        self._replay_session: ReplaySession | None = None
        self._recording_session: RecordingSession | None = None

    def returns(
        self, stdout: str = "", stderr: str = "", exit_code: int = 0
    ) -> typ.Self:
        """Set the static response and return ``self``.

        Parameters
        ----------
        stdout, stderr : str
            Output streams returned by the command.
        exit_code : int
            Exit status returned by the command.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.response = Response(stdout=stdout, stderr=stderr, exit_code=exit_code)
        self.handler = None
        return self

    def runs(
        self,
        handler: cabc.Callable[[Invocation], tuple[str, str, int] | Response],
    ) -> typ.Self:
        """Use *handler* to generate responses dynamically.

        The handler runs in the test process on an IPC request-handler worker
        thread, not in the shim subprocess. Path arguments may be relative to
        the invoked command's working directory, but ``Invocation`` does not
        include that directory. Opening a relative argument directly in the
        handler resolves it against the test process's working directory.
        Provide the invoking working directory separately (for example, through
        a closure) or use absolute paths.

        Parameters
        ----------
        handler : collections.abc.Callable
            Function receiving an invocation and returning a ``Response`` or
            ``(stdout, stderr, exit_code)`` tuple.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.

        """

        def _wrap(invocation: Invocation) -> Response:
            """Convert the handler result into a ``Response``."""
            result = handler(invocation)
            if isinstance(result, Response):
                return result
            match result:
                case (str() as stdout, str() as stderr, int() as exit_code):
                    return Response(stdout=stdout, stderr=stderr, exit_code=exit_code)
                case _:
                    msg = (
                        "Handler result must be a tuple of (str, str, int), "
                        f"got {type(result)}: {result}"
                    )
                    raise TypeError(msg)

        self.handler = _wrap
        return self

    # ------------------------------------------------------------------
    # Expectation configuration via delegation
    # ------------------------------------------------------------------
    def with_args(self, *args: str) -> typ.Self:
        """Require the command to be invoked with *args*.

        Parameters
        ----------
        *args : str
            Exact command arguments expected at invocation time.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.expectation.with_args(*args)
        return self

    def with_matching_args(self, *matchers: ArgMatcher) -> typ.Self:
        """Match arguments using literal strings or matcher predicates.

        Parameters
        ----------
        *matchers : str or collections.abc.Callable
            A literal string requires exact equality; a callable acts as a
            predicate. One matcher is required per positional argument.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.

        Raises
        ------
        ExpectationConfigurationError
            If an argument expectation is already configured, or a matcher is
            neither a string nor callable.
        """  # ruff: ignore[extraneous-docstring-exception] - raised by the delegated Expectation method
        self.expectation.with_matching_args(*matchers)
        return self

    def with_stdin(self, data: str | cabc.Callable[[str], object]) -> typ.Self:
        """Expect the given stdin ``data`` or matcher.

        Parameters
        ----------
        data : str or collections.abc.Callable
            Exact stdin text or predicate used for matching. Predicate results
            are coerced with ``bool``; an exception counts as a non-match.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.expectation.with_stdin(data)
        return self

    def with_env(self, mapping: dict[str, str]) -> typ.Self:
        """Expect the provided environment mapping.

        Parameters
        ----------
        mapping : dict[str, str]
            Environment entries expected at invocation time.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.expectation.with_env(mapping)
        return self

    def times(self, count: int) -> typ.Self:
        """Require the command to be invoked exactly ``count`` times.

        Alias for :meth:`times_called`; see there for the count rules and the
        errors raised for an invalid count.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.expectation.times(count)
        return self

    def times_called(self, count: int) -> typ.Self:
        """Verify the spy was called ``count`` times.

        This is the spy-flavoured alias of :meth:`times` and shares its
        enforcement rules: mocks and spies are checked during verification,
        while stubs do not record invocations. Calling this method marks the
        count as explicit; an uncounted spy stays observational. The
        expectation validates the count before storing it, so an invalid value
        leaves this double unchanged.

        Parameters
        ----------
        count : int
            Required invocation count. Must be a non-negative integer; a zero
            count requires the command not to be invoked at all.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.

        Raises
        ------
        TypeError
            If *count* is a bool or not an integer.
        ValueError
            If *count* is negative.
        """  # ruff: ignore[extraneous-docstring-exception] - the expectation raises these caller-visible failures
        self.expectation.times_called(count)
        return self

    def in_order(self) -> typ.Self:
        """Mark this double's expectation ordered.

        The expectation's flag is the only ordering state. Verification uses
        double creation order as the sequence, so toggling the flag never
        repositions a double.

        This method applies the bounded-journal guard before changing the
        flag. Calling ``self.expectation.in_order()`` directly sets the flag
        and defers the same guard to verification, where it raises
        ``ExpectationConfigurationError`` if stub history was discarded. The
        guard is retained deliberately: it keeps the flag change atomic with
        recording and preserves the immediate discarded-history error required
        by the bounded-journal contract.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.

        Raises
        ------
        ExpectationConfigurationError
            If a bounded journal already discarded calls to this command.
        """  # ruff: ignore[extraneous-docstring-exception] - _register_order raises this caller-visible failure
        self.controller._register_order(self.expectation)
        return self

    def any_order(self) -> typ.Self:
        """Mark this double's expectation unordered.

        This delegates to ``self.expectation.any_order()`` and removes the
        double from the ordered sequence without moving any other expectation.

        Returns
        -------
        typ.Self
            This double, for fluent configuration.
        """
        self.expectation.any_order()
        return self

    def passthrough(self) -> typ.Self:
        """Execute the real command while recording invocations.

        Returns
        -------
        typ.Self
            This spy, for fluent configuration.

        Raises
        ------
        ValueError
            If this double is not a spy or already has a replay session.
        """
        if self.kind is not DoubleKind.SPY:
            msg = "passthrough() is only valid for spies"
            raise ValueError(msg)
        if self._replay_session is not None:
            msg = "passthrough() cannot be combined with replay()"
            raise ValueError(msg)
        self.passthrough_mode = True
        return self

    def record(
        self,
        fixture_path: str | Path,
        *,
        scrubber: Scrubber | None = None,
        env_allowlist: list[str] | None = None,
    ) -> typ.Self:
        """Enable recording of passthrough invocations to a fixture file.

        Must be called after :meth:`passthrough`. Creates and starts a
        :class:`~cmd_mox.record.session.RecordingSession` that will capture
        each passthrough result via the coordinator.

        Parameters
        ----------
        fixture_path:
            Destination path for the fixture JSON file.
        scrubber:
            Optional scrubber for sanitizing recordings before persistence.
            A scrubber that also satisfies
            :class:`~cmd_mox.record.scrubber.RuleReportingScrubber` reports
            the rules it applied, and those rules are saved in the fixture
            alongside the recordings.
        env_allowlist:
            Environment variable keys to include in recordings when present.

        Returns
        -------
        typ.Self
            This double, allowing further fluent configuration.

        Raises
        ------
        ValueError
            If passthrough mode is not enabled.
        RuntimeError
            If a recording session already exists.
        """
        if not self.passthrough_mode:
            msg = "record() requires passthrough(); call it first"
            raise ValueError(msg)
        if self._recording_session is not None:
            msg = "record() already called; finalize the existing session first"
            raise RuntimeError(msg)

        from pathlib import Path as _Path

        from .record.session import RecordingSession as _RecordingSession

        self._recording_session = _RecordingSession(
            fixture_path=_Path(fixture_path),
            scrubber=scrubber,
            env_allowlist=env_allowlist or [],
        )
        self._recording_session.start()
        return self

    def replay(
        self,
        fixture_path: str | Path,
        *,
        strict: bool = True,
    ) -> typ.Self:
        """Attach and eagerly load a replay fixture for a spy.

        Parameters
        ----------
        fixture_path : str or pathlib.Path
            Fixture JSON file to load.
        strict : bool
            Whether replay matching includes stdin and environment values.
            The fluent name stays ``strict`` because the user's guide
            documents it; it is forwarded to ``ReplaySession`` as
            ``strict_matching``, the name that layer and ``InvocationMatcher``
            share.

        Returns
        -------
        typ.Self
            This spy, for fluent configuration.

        Raises
        ------
        FileNotFoundError
            If the replay fixture does not exist.
        ValueError
            If this double is not a spy, is configured for passthrough, or
            the replay fixture is invalid.
        RuntimeError
            If a replay session already exists.
        """  # ruff: ignore[extraneous-docstring-exception] - ReplaySession.load propagates fixture-load failures.
        if self.kind is not DoubleKind.SPY:
            msg = "replay() is only valid for spies"
            raise ValueError(msg)
        if self.passthrough_mode:
            msg = "replay() cannot be combined with passthrough()"
            raise ValueError(msg)
        if self._replay_session is not None:
            msg = "replay() already called; finalize the existing session first"
            raise RuntimeError(msg)

        from pathlib import Path as _Path

        from .record.replay import ReplaySession as _ReplaySession

        # The fluent ``strict`` keyword is the documented spelling; from here
        # down every layer calls the same flag ``strict_matching``.
        replay_session = _ReplaySession(
            fixture_path=_Path(fixture_path),
            strict_matching=strict,
        )
        replay_session.load()
        self._replay_session = replay_session
        return self

    @property
    def has_recording_session(self) -> bool:
        """Whether a recording session is attached.

        Returns
        -------
        bool
            ``True`` when recording is configured for this double.
        """
        return self._recording_session is not None

    @property
    def recording_session(self) -> RecordingSession | None:
        """The attached recording session, or ``None``.

        Returns
        -------
        RecordingSession or None
            Active recording session, if configured.
        """
        return self._recording_session

    @property
    def has_replay_session(self) -> bool:
        """Whether a replay session is attached.

        Returns
        -------
        bool
            ``True`` when replay is configured for this double.
        """
        return self._replay_session is not None

    @property
    def replay_session(self) -> ReplaySession | None:
        """The attached replay session, or ``None``.

        Returns
        -------
        ReplaySession or None
            Active replay session, if configured.
        """
        return self._replay_session

    # ------------------------------------------------------------------
    # Matching helpers
    # ------------------------------------------------------------------
    def matches(self, invocation: Invocation) -> bool:
        """Return whether *invocation* satisfies the expectation.

        The command name is checked before expectation matching so a double
        cannot accept an invocation owned by another command.

        Parameters
        ----------
        invocation : Invocation
            Invocation to compare with this double's expectation.

        Returns
        -------
        bool
            ``True`` when command and expectation criteria match.
        """
        if invocation.command != self.name:
            return False
        return self.expectation.matches(invocation)

    @property
    def is_expected(self) -> bool:
        """Whether this double is a mock.

        Returns
        -------
        bool
            ``True`` only for :attr:`DoubleKind.MOCK`.
        """
        return self.kind is DoubleKind.MOCK

    @property
    def is_recording(self) -> bool:
        """Whether this double records invocations.

        Returns
        -------
        bool
            ``True`` for mocks and spies.
        """
        return self.kind in {DoubleKind.MOCK, DoubleKind.SPY}

    @property
    def call_count(self) -> int:
        """The number of recorded invocations.

        Returns
        -------
        int
            Number of invocations recorded by this double.
        """
        return len(self.invocations)

    def record_invocation(self, invocation: Invocation) -> None:
        """Append *invocation* to this double's history when it records calls.

        Mocks and spies record invocations; stubs do not. This method is the
        single owner of that rule for controller dispatch paths. The
        controller's verification journal and any recording session are
        separate mechanisms and are not affected.

        Parameters
        ----------
        invocation : Invocation
            The completed invocation to record.
        """
        if self.is_recording:
            self.invocations.append(invocation)

    # ------------------------------------------------------------------
    # Spy assertions
    # ------------------------------------------------------------------
    def assert_called(self) -> None:
        """Raise ``AssertionError`` if this spy was never invoked.

        Raises
        ------
        TypeError
            If this double is not a spy.
        AssertionError
            If no invocation was recorded.
        """  # ruff: ignore[extraneous-docstring-exception] - TypeError is raised by the validation helper invoked below
        self._validate_spy_usage("assert_called")
        if not self.invocations:
            msg = (
                f"Expected {self.name!r} to be called at least once but it was"
                " never called"
            )
            raise AssertionError(msg)

    def assert_not_called(self) -> None:
        """Raise ``AssertionError`` if this spy was invoked.

        Raises
        ------
        TypeError
            If this double is not a spy.
        AssertionError
            If any invocation was recorded.
        """  # ruff: ignore[extraneous-docstring-exception] - TypeError is raised by the validation helper invoked below
        self._validate_spy_usage("assert_not_called")
        if self.invocations:
            last = self.invocations[-1]
            safe_args = format_args(last.command, last.args)
            msg = (
                f"Expected {self.name!r} to be uncalled but it was called"
                f" {len(self.invocations)} time(s); "
                f"last args={safe_args!r}, stdin={last.stdin!r}, "
                f"env={mask_env_mapping(last.env)!r}"
            )
            raise AssertionError(msg)

    def assert_called_with(
        self,
        *args: str,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Assert the most recent call used the given arguments and context.

        Parameters
        ----------
        *args : str
            Expected command arguments.
        stdin : str or None
            Expected stdin text, when supplied.
        env : dict[str, str] or None
            Expected environment mapping, when supplied.

        Raises
        ------
        TypeError
            If this double is not a spy.
        AssertionError
            If no invocation has been recorded, or the most recent
            invocation's args, stdin (when supplied), or env (when supplied)
            differ from the expectations.

        """  # ruff: ignore[extraneous-docstring-exception] - AssertionError is raised by the validation helpers invoked below
        self._validate_spy_usage("assert_called_with")
        invocation = self._get_last_invocation()
        self._validate_arguments(invocation, args)
        self._validate_stdin(invocation, stdin)
        self._validate_environment(invocation, env)

    # ------------------------------------------------------------------
    # Spy assertion helpers
    # ------------------------------------------------------------------
    def _validate_spy_usage(self, method_name: str) -> None:
        """Reject assertion helpers called on a double that is not a spy."""
        if self.kind is not DoubleKind.SPY:
            msg = f"{method_name}() is only valid for spies"
            raise TypeError(msg)

    def _get_last_invocation(self) -> Invocation:
        """Return the most recent invocation, failing if none was recorded."""
        if not self.invocations:
            msg = f"Expected {self.name!r} to be called but it was never called"
            raise AssertionError(msg)
        return self.invocations[-1]

    def _assert_equal[T](
        self,
        label: str,
        actual: T,
        expected: T,
        *,
        render: cabc.Callable[[T], str] = repr,
    ) -> None:
        """Raise ``AssertionError`` if *actual* != *expected*.

        The *label* provides contextual information for the error message,
        yielding a consistent formatting across different validations. Change
        *render* only for diagnostics that must not print the raw values.

        Raises
        ------
        AssertionError
            If ``actual`` and ``expected`` differ.
        """
        if actual != expected:
            msg = (
                f"{self.name!r} called with {label} {render(actual)}, "
                f"expected {render(expected)}"
            )
            raise AssertionError(msg)

    def _render_arguments(
        self,
        args: tuple[str, ...],
        *,
        actual_args: tuple[str, ...],
        expected_args: tuple[str, ...],
    ) -> str:
        """Render one side of an argument comparison for the mismatch message."""
        return render_argument_side(
            self.name,
            args,
            actual_args=actual_args,
            expected_args=expected_args,
        )

    def _validate_arguments(
        self, invocation: Invocation, expected_args: tuple[str, ...]
    ) -> None:
        """Assert that the invocation's arguments equal *expected_args*."""
        actual_args = tuple(invocation.args)
        self._assert_equal(
            "args",
            actual_args,
            expected_args,
            # Only the opposite tuple contributes cross-masking; positions
            # within each tuple are already handled by format_args.
            render=functools.partial(
                self._render_arguments,
                actual_args=actual_args,
                expected_args=expected_args,
            ),
        )

    def _validate_optional_attr[T](
        self, label: str, actual: T | None, expected: T | None
    ) -> None:
        """Compare one optional invocation attribute against its expectation.

        ``None`` means the caller did not constrain the attribute, so it is
        left unchecked rather than compared against a recorded ``None``.
        """
        if expected is not None:
            self._assert_equal(label, actual, expected)

    def _validate_stdin(
        self, invocation: Invocation, expected_stdin: str | None
    ) -> None:
        """Assert that stdin matches *expected_stdin* when one is supplied."""
        self._validate_optional_attr("stdin", invocation.stdin, expected_stdin)

    def _validate_environment(
        self, invocation: Invocation, expected_env: dict[str, str] | None
    ) -> None:
        # ``None`` still means "unconstrained", but the comparison must stay on
        # the raw mappings; only the failure message is rendered from masked
        # copies so recorded and expected data are never mutated.
        """Assert that the environment matches *expected_env* when supplied."""
        if expected_env is not None:
            self._assert_equal(
                "env",
                invocation.env,
                expected_env,
                render=lambda mapping: repr(mask_env_mapping(mapping)),
            )

    def __repr__(self) -> str:
        """Return debugging representation with name, kind, and response.

        Returns
        -------
        str
            Debugging representation of this double.
        """
        return (
            f"CommandDouble(name={self.name!r}, "
            f"kind={self.kind!r}, "
            f"response={self.response!r})"
        )

    __str__ = __repr__
