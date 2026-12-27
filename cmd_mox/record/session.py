"""RecordingSession: manages capture of passthrough invocations to fixtures.

A ``RecordingSession`` collects ``(Invocation, Response)`` pairs from
passthrough spy executions, filters environment variables to a safe subset,
and persists the results as a versioned JSON fixture file.

Lifecycle: ``start()`` -> ``record()`` (one or more) -> ``finalize()``.
"""

from __future__ import annotations

import dataclasses as dc
import datetime as dt
import threading
import typing as typ
from pathlib import Path

from cmd_mox.errors import LifecycleError

from .env_filter import filter_env_subset
from .fixture import FixtureFile, FixtureMetadata, RecordedInvocation
from .scrubber import RuleReportingScrubber, ScrubbingRule

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox.ipc import Invocation, Response

    from .scrubber import Scrubber


def _normalize_command_filter(command_filter: str | list[str] | None) -> list[str]:
    """Normalize a command filter to case-folded entries.

    Returns
    -------
    list[str]
        A fresh list with every entry normalized.  ``None`` and an empty
        input list both produce an empty list, which disables filtering.
        Copying the input keeps later caller mutations from changing what
        this session records.
    """
    entries = [command_filter] if isinstance(command_filter, str) else command_filter
    return [entry.lower() for entry in entries or []]


class RecordingSession:
    """Capture passthrough invocations and persist them as a fixture file.

    Parameters
    ----------
    fixture_path : Path | str
        Destination path for the fixture JSON file.
    scrubber : Scrubber | None
        Optional scrubber for sanitizing recordings before persistence.  A
        scrubber that also satisfies
        :class:`~cmd_mox.record.scrubber.RuleReportingScrubber` reports the
        rules it applied; the session persists those rules, deduplicated by
        value in first-seen order, alongside the recordings.
    env_allowlist : list[str] | None
        Additional environment variable keys to include when present.
    command_filter : str | list[str] | None
        If set, only record invocations matching the given command name(s).
        Matching ignores case, and entries are stored lower-cased in a fresh
        list, so later mutation of a supplied list has no effect.  ``None``
        and an empty list disable filtering; an empty-string entry matches
        only the empty command name.  The command's own spelling is compared
        as given: paths such as ``/usr/bin/git`` and extensions such as
        ``git.exe`` are not stripped, so neither matches an entry of ``git``.
    """

    def __init__(
        self,
        fixture_path: Path | str,
        *,
        scrubber: Scrubber | None = None,
        env_allowlist: list[str] | None = None,
        command_filter: str | list[str] | None = None,
    ) -> None:
        """Configure the fixture destination, scrubber, env allowlist, and filter."""
        self._fixture_path = Path(fixture_path)
        self._scrubber = scrubber
        self._env_allowlist: list[str] = list(env_allowlist or [])
        self._command_filter: list[str] = _normalize_command_filter(command_filter)

        self._recordings: list[RecordedInvocation] = []
        # Rules a RuleReportingScrubber attributed to accepted recordings,
        # deduplicated in first-seen order.
        self._applied_rules: list[ScrubbingRule] = []
        self._lock = threading.Lock()
        # Serializes the whole finalize sequence.  _lock stays reserved for
        # short state transitions so file I/O never holds it.
        self._finalize_lock = threading.Lock()
        self._started_at: dt.datetime | None = None
        self._finalized: bool = False
        self._fixture_file: FixtureFile | None = None

    @property
    def fixture_path(self) -> Path:
        """The destination path for the fixture JSON file."""
        return self._fixture_path

    @property
    def is_started(self) -> bool:
        """Whether the session has been started."""
        return self._started_at is not None

    def start(self) -> None:
        """Begin the recording session.

        Raises
        ------
        LifecycleError
            If the session has already been finalized.
        """
        # The finalized check and the timestamp assignment share one critical
        # section so a concurrent finalize() cannot interleave between them.
        with self._lock:
            if self._finalized:
                msg = "Cannot start a finalized recording session"
                raise LifecycleError(msg)
            self._started_at = dt.datetime.now(dt.UTC)

    def _validate_record_preconditions(self, duration_ms: int) -> None:
        """Validate preconditions before recording an invocation.

        Must be called while holding ``self._lock`` so the ``_finalized``
        check and the subsequent state snapshot cannot race a finalize().

        Parameters
        ----------
        duration_ms : int
            Wall-clock execution time in milliseconds to validate.

        Raises
        ------
        LifecycleError
            If the session has not been started or has been finalized.
        ValueError
            If ``duration_ms`` is negative.
        """
        if self._started_at is None:
            msg = "Recording session has not been started; call start() first"
            raise LifecycleError(msg)
        if self._finalized:
            msg = "Cannot record after the session has been finalized"
            raise LifecycleError(msg)
        if duration_ms < 0:
            msg = f"duration_ms must be non-negative, got {duration_ms}"
            raise ValueError(msg)

    def _should_record_command(self, command: str) -> bool:
        """Return whether *command* passes the configured command filter."""
        # An absent or empty filter means "record everything"; an empty string
        # entry is still a real filter that matches only the empty command.
        if len(self._command_filter) == 0:
            return True
        return command.lower() in self._command_filter

    @staticmethod
    def _copy_rule(rule: ScrubbingRule) -> ScrubbingRule:
        """Return a plain copy of *rule* with an independent ``applied_to`` list.

        Constructing the base type rather than using :func:`dataclasses.replace`
        keeps a reported subclass's ``__post_init__`` and ``__eq__`` from
        running under the session lock during a later copy or deduplication.

        Returns
        -------
        ScrubbingRule
            A base-class rule carrying the same field values.
        """
        return ScrubbingRule(
            pattern=rule.pattern,
            replacement=rule.replacement,
            applied_to=list(rule.applied_to),
            description=rule.description,
        )

    def _merge_applied_rules(
        self, rules: cabc.Iterable[ScrubbingRule]
    ) -> list[ScrubbingRule]:
        """Return already-copied *rules* merged into a copy of the current list.

        The caller must hold ``self._lock`` and commit the returned list only
        after the merge completes.  Copying happens before the lock is taken,
        so a lazy rule sequence cannot re-enter the session while it is held.

        Returns
        -------
        list[ScrubbingRule]
            The current rules in order, followed by first-seen reported rules
            that are not already present.
        """
        merged = list(self._applied_rules)
        for rule in rules:
            if rule not in merged:
                merged.append(rule)
        return merged

    def _build_recording(
        self,
        invocation: Invocation,
        response: Response,
        *,
        duration_ms: int,
        explicit_keys: cabc.Iterable[str] | None,
    ) -> RecordedInvocation:
        """Build the provisional recording; the caller must hold ``self._lock``."""
        env_subset = filter_env_subset(
            invocation.env,
            command=invocation.command,
            allowlist=self._env_allowlist,
            explicit_keys=explicit_keys,
        )
        return RecordedInvocation(
            # Provisional only: the append-order sequence is assigned once the
            # scrubber has returned.
            sequence=-1,
            command=invocation.command,
            args=list(invocation.args),
            stdin=invocation.stdin,
            env_subset=env_subset,
            cwd=invocation.cwd,
            stdout=response.stdout,
            stderr=response.stderr,
            exit_code=response.exit_code,
            timestamp=dt.datetime.now(dt.UTC).isoformat(),
            duration_ms=duration_ms,
        )

    def _scrub_recording(
        self, recording: RecordedInvocation
    ) -> tuple[RecordedInvocation, list[ScrubbingRule]]:
        """Scrub *recording* outside the lock and copy any reported rules.

        Returns
        -------
        tuple[RecordedInvocation, list[ScrubbingRule]]
            The sanitized recording and independent copies of the rules a
            reporting scrubber attributed to it.  A plain scrubber reports no
            rules.
        """
        if self._scrubber is None:
            return recording, []
        if isinstance(self._scrubber, RuleReportingScrubber):
            scrubbed, reported = self._scrubber.scrub_with_rules(recording)
            # Iteration may re-enter the session, and a failure must discard
            # the recording rather than commit a partial rule set.
            return scrubbed, [self._copy_rule(rule) for rule in reported]
        return self._scrubber.scrub(recording), []

    def record(
        self,
        invocation: Invocation,
        response: Response,
        *,
        duration_ms: int = 0,
        explicit_keys: cabc.Iterable[str] | None = None,
    ) -> None:
        """Record a single passthrough invocation.

        Parameters
        ----------
        invocation : Invocation
            The captured command invocation.
        response : Response
            The response from the real command execution.
        duration_ms : int
            Wall-clock execution time in milliseconds (default ``0``).
        explicit_keys : collections.abc.Iterable[str] | None
            Keys requested through ``.with_env()`` for this request.  They
            override the system-key and sensitive-name exclusions, but never
            the CmdMox-internal exclusion, and are recorded only when present
            in ``invocation.env``.

        Raises
        ------
        LifecycleError
            If the session has not been started or has been finalized.
        ValueError
            If ``duration_ms`` is negative.

        Notes
        -----
        A scrubber satisfying
        :class:`~cmd_mox.record.scrubber.RuleReportingScrubber` reports the
        rules it applied to this recording.  The session materializes the
        reported sequence and normalizes each rule to a plain ``ScrubbingRule``
        outside its state lock, so iteration and subclass hooks may call back
        into the session without deadlocking.  It then merges the copied
        rules, deduplicated by value in first-seen order, in the same critical
        section that appends the recording.  A scrubber failure, an iterator
        failure, or a ``finalize()`` that wins the race stores neither the
        recording nor its rules.

        """  # ruff: ignore[extraneous-docstring-exception] - _validate_record_preconditions propagates these caller-visible failures.
        # Build under _lock so a concurrent finalize() cannot snapshot
        # _recordings between the lifecycle check and the build.
        with self._lock:
            self._validate_record_preconditions(duration_ms)

            if not self._should_record_command(invocation.command):
                return

            recording = self._build_recording(
                invocation,
                response,
                duration_ms=duration_ms,
                explicit_keys=explicit_keys,
            )

        # Scrub outside _lock so a scrubber may call back into the session
        # without deadlocking and so independent scrubs can run concurrently.
        recording, copied_rules = self._scrub_recording(recording)

        with self._lock:
            # Finalization may have run while the scrubber held the recording.
            if self._finalized:
                msg = "Cannot record after the session has been finalized"
                raise LifecycleError(msg)
            merged_rules = self._merge_applied_rules(copied_rules)
            recording = dc.replace(recording, sequence=len(self._recordings))
            self._recordings.append(recording)
            self._applied_rules = merged_rules

    def finalize(self) -> FixtureFile:
        """Finalize the session and persist the fixture to disk.

        The session must have been started.  Concurrent calls are serialized:
        when the first save succeeds, exactly one fixture is built and written
        and every caller receives that same object.  If the save fails, the
        session remains finalized but no fixture is cached, so a later call
        builds and writes another fixture.

        The fixture snapshots the accepted recordings and any rules reported
        by a rule-reporting scrubber.  Each rule and its ``applied_to`` list
        is copied, so later mutation of the reported objects cannot change
        the fixture or the cached return value.

        Returns
        -------
        FixtureFile
            The assembled fixture file that was persisted.

        Raises
        ------
        LifecycleError
            If the session has not been started.
        cmd_mox._atomic_write.AtomicWriteError
            If the fixture cannot be written.  A previous complete fixture at
            the destination is left in place when replacement did not occur.
        """  # ruff: ignore[extraneous-docstring-exception] - FixtureFile.save propagates this caller-visible failure.
        # Hold the finalize lock across the cache check, snapshot, write, and
        # cache assignment.  _lock is taken only while reading or updating
        # in-memory state, so file I/O never blocks record() or start().
        with self._finalize_lock:
            if self._fixture_file is not None:
                return self._fixture_file

            with self._lock:
                if self._started_at is None:
                    msg = "Recording session has not been started; call start() first"
                    raise LifecycleError(msg)
                self._finalized = True
                fixture = FixtureFile(
                    version=FixtureFile.SCHEMA_VERSION,
                    metadata=FixtureMetadata.create(),
                    recordings=list(self._recordings),
                    scrubbing_rules=[
                        self._copy_rule(rule) for rule in self._applied_rules
                    ],
                )

            fixture.save(self._fixture_path)
            self._fixture_file = fixture
            return fixture
