"""Scrubbing contracts and rule metadata for fixture sanitization.

The module defines three contracts:

``ScrubbingRule``
    The serialized description of one pattern-replacement rule and the
    recording fields it targets.  Rules are metadata: this module does not
    apply them, and no default redaction patterns ship here.
``Scrubber``
    The minimal protocol for sanitizing a recording before persistence.
``RuleReportingScrubber``
    An optional extension for scrubbers that also report the rules they
    applied, so a recording session can persist them with the fixture.

The concrete default-pattern scrubber remains roadmap item 12.3.1.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from ._schema import _optional_str, _require_object, _require_str, _require_str_list

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from .fixture import RecordedInvocation

#: Recording fields a rule targets when the caller names none.  The tuple is
#: immutable so no caller can change the default seen by later rules; each
#: rule receives its own mutable copy.
DEFAULT_APPLIED_TO: typ.Final[tuple[str, ...]] = ("env", "stdout", "stderr")


class ScrubbingRuleDict(typ.TypedDict):
    """Typed dictionary shape for serialized scrubbing rules."""

    pattern: str
    replacement: str
    applied_to: list[str]
    description: str | None


@dc.dataclass(slots=True)
class ScrubbingRule:
    """A single pattern-replacement rule applied during scrubbing.

    Attributes
    ----------
    pattern : str
        Regular-expression pattern matched against the recorded fields.
    replacement : str
        Replacement text substituted for each match.
    applied_to : list[str]
        Recording fields the rule targets.  Defaults to a fresh copy of
        :data:`DEFAULT_APPLIED_TO`.
    description : str
        Human-readable explanation, reserialized as ``None`` when empty.
    """

    pattern: str
    replacement: str
    applied_to: list[str] = dc.field(
        default_factory=lambda: list(DEFAULT_APPLIED_TO),
    )
    description: str = ""

    def to_dict(self) -> ScrubbingRuleDict:
        """Return a JSON-serializable mapping.

        Returns
        -------
        ScrubbingRuleDict
            Serialized scrubbing rule fields.
        """
        return ScrubbingRuleDict(
            pattern=self.pattern,
            replacement=self.replacement,
            applied_to=list(self.applied_to),
            description=self.description or None,
        )

    @classmethod
    def from_dict(
        cls, data: cabc.Mapping[str, object], *, path: str = ""
    ) -> ScrubbingRule:
        """Construct a rule from a JSON-compatible mapping.

        Parameters
        ----------
        data : collections.abc.Mapping[str, object]
            Serialized scrubbing rule fields.
        path : str
            Schema path used in validation errors.

        Returns
        -------
        ScrubbingRule
            Parsed scrubbing rule.

        Raises
        ------
        ValueError
            If a required field is missing or has the wrong type.
        """  # ruff: ignore[docstring-extraneous-exception] - _schema helpers raise this caller-visible error.
        rule = _require_object(data, path)
        return cls(
            pattern=_require_str(rule, "pattern", path=path),
            replacement=_require_str(rule, "replacement", path=path),
            applied_to=_require_str_list(rule, "applied_to", path=path),
            description=_optional_str(rule, "description", path=path) or "",
        )


@typ.runtime_checkable
class Scrubber(typ.Protocol):
    """Protocol for scrubbing sensitive data from recorded invocations.

    Notes
    -----
    A :class:`~cmd_mox.record.session.RecordingSession` calls :meth:`scrub`
    outside its state lock.  An implementation may therefore call back into
    the session without deadlocking, and independent scrubs may run
    concurrently.  Implementations must be thread-safe when one session is
    shared across threads, and must not assume that any session lock is held.

    The provisional recording is read-only input: treat *recording* as
    immutable and return the sanitized value, for example by calling
    :func:`dataclasses.replace`.  Mutating the argument in place is not
    supported.  The session appends only the returned value, and it may
    discard the argument without appending it, so an in-place edit can be lost.

    The returned recording is appended only after the call returns.  The
    ``sequence`` field read from the provisional recording is ignored: the
    session assigns the append-order sequence after scrubbing, so a scrubber
    cannot choose or reorder sequences.

    Raising an exception rejects the recording.  The exception propagates to
    the caller of ``record()``, the recording is discarded, and no sequence
    number is consumed.  If another thread finalizes the session while a
    scrubber is running, that pending recording is rejected with
    :class:`~cmd_mox.errors.LifecycleError`.
    """

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        """Return a sanitized copy of *recording*.

        Parameters
        ----------
        recording : RecordedInvocation
            The provisional recording, which must be treated as read-only.
            Its ``sequence`` is a placeholder that the session replaces after
            this method returns.

        Returns
        -------
        RecordedInvocation
            The sanitized recording to append.  Return a new value rather than
            mutating *recording* in place.

        Raises
        ------
        Exception
            Propagated to the ``record()`` caller and discards the recording.
        """


@typ.runtime_checkable
class RuleReportingScrubber(Scrubber, typ.Protocol):
    """Protocol for a scrubber that also reports the rules it applied.

    A recording session dispatches to :meth:`scrub_with_rules` when its
    scrubber satisfies this protocol, and to :meth:`Scrubber.scrub` otherwise.
    Reporting is optional: a scrubber that implements only ``scrub()`` keeps
    working and simply leaves the fixture's rule list empty.

    Notes
    -----
    The session calls the method outside its state lock, exactly as it calls
    :meth:`Scrubber.scrub`.  Implementations must be thread-safe when one
    session is shared across threads and must not assume that any session lock
    is held.

    The returned recording follows the same contract as
    :meth:`Scrubber.scrub`: treat the argument as read-only, return a new
    value, and raise to reject the recording.  A reported rule is attributed
    only when the session accepts the recording.  If the method raises, or a
    concurrent ``finalize()`` rejects the pending recording, neither the
    recording nor its rules are stored.

    Rules are merged in report order and deduplicated by value equality,
    keeping the first occurrence.  The session normalizes each rule to a plain
    :class:`ScrubbingRule` with its own ``applied_to`` list before storing it,
    so mutating the reported objects afterwards cannot change the persisted
    fixture, and a subclass hook never runs under the session lock.  The
    sequence is materialized and copied before the session acquires its state
    lock, so iteration may call back into the session without deadlocking; an
    iterator that raises part-way discards both the recording and every rule.

    Rule metadata is persisted verbatim.  ``pattern``, ``replacement`` and
    ``description`` are written to the fixture unchanged, so report generic
    patterns and never embed the secret values a rule redacts, for example by
    escaping a literal token into ``pattern``.  A fixture carrying such a
    value defeats the scrubbing it was meant to perform.

    Do not call ``record()`` on the same session from this method or while
    iterating the returned sequence: it re-enters the scrubber and can recurse
    without bound.  A call to ``finalize()`` from either place rejects the
    pending recording.
    """

    def scrub_with_rules(
        self, recording: RecordedInvocation
    ) -> tuple[RecordedInvocation, cabc.Sequence[ScrubbingRule]]:
        """Return the sanitized recording and the rules it applied.

        Parameters
        ----------
        recording : RecordedInvocation
            The provisional recording, which must be treated as read-only.
            Its ``sequence`` is a placeholder that the session replaces after
            this method returns.

        Returns
        -------
        tuple[RecordedInvocation, collections.abc.Sequence[ScrubbingRule]]
            The sanitized recording to append, and the rules considered
            applied to it.  Return an empty sequence when no rule applies.

        Raises
        ------
        Exception
            Propagated to the ``record()`` caller.  The recording and its
            reported rules are both discarded.
        """
