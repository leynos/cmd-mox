"""InvocationMatcher: best-fit selection for replay invocations.

The ``InvocationMatcher`` class selects the best-fit recording from a list
of candidates based on command, args, stdin, and environment matching.
It supports both strict mode (all criteria must match) and fuzzy mode
(only command and args are required).

The matcher uses a lexicographic scoring tuple to deterministically select
the most appropriate recording when multiple candidates qualify.  When two
candidates score equally, the one with the lower ``sequence`` value wins; an
exact tie keeps the candidate encountered first.  Callers supply the candidate
pool: ``ReplaySession`` filters consumed indices and passes the remaining
``(original_index, recording)`` pairs in fixture order.  ``find_match()``
accepts only this indexed candidate pool; the earlier ``(recordings,
consumed)`` shape was intentionally removed, so direct callers of this
advanced-use export must filter consumed recordings themselves.
"""

from __future__ import annotations

import typing as typ
import warnings

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox.ipc import Invocation

    from .fixture import RecordedInvocation


class InvocationMatcher:
    """Select best-fit recordings for replay invocations.

    The matcher is stateless: callers decide which candidates are eligible,
    and selection only reads the invocation and the supplied recordings.

    Parameters
    ----------
    strict_matching : bool, optional
        When ``True`` (the default), all matching criteria must be satisfied
        (command, args, stdin, and env_subset).  When ``False``, only command
        and args are required.  ``None`` means the argument was omitted and
        selects the strict default, which lets the constructor tell an
        omitted argument from an explicit ``True``.  This is the same flag
        ``ReplaySession`` exposes, so one name spans the replay layers.
    strict : bool, optional
        Deprecated alias for *strict_matching*, kept for callers written
        against the previous keyword.  Supplying it emits a
        ``DeprecationWarning``.  Pass at most one of the two names.

    Raises
    ------
    TypeError
        If both *strict_matching* and the deprecated *strict* keyword are
        supplied, because the intended mode is then ambiguous.
    """

    def __init__(
        self,
        *,
        strict_matching: bool | None = None,
        strict: bool | None = None,
    ) -> None:
        """Store whether every matching criterion must be satisfied."""
        if strict_matching is not None and strict is not None:
            # Refuse the ambiguous call rather than silently letting one name
            # win; the caller almost certainly meant to pass only one.
            msg = (
                "InvocationMatcher() received both 'strict_matching' and the "
                "deprecated 'strict'; pass only 'strict_matching'"
            )
            raise TypeError(msg)
        if strict is not None:
            warnings.warn(
                "InvocationMatcher(strict=...) is deprecated; "
                "use strict_matching=... instead",
                DeprecationWarning,
                stacklevel=2,
            )
            strict_matching = strict
        self._strict_matching = True if strict_matching is None else strict_matching

    def matches(
        self,
        invocation: Invocation,
        recording: RecordedInvocation,
    ) -> bool:
        """Check if a recording is compatible with an invocation.

        This is a pure boolean predicate that does not modify state.

        Parameters
        ----------
        invocation : Invocation
            The live invocation to match.
        recording : RecordedInvocation
            The recorded invocation to test.

        Returns
        -------
        bool
            ``True`` if the recording is compatible, ``False`` otherwise.
        """
        if invocation.command != recording.command:
            return False
        if invocation.args != recording.args:
            return False

        if not self._strict_matching:
            return True

        # Strict mode: stdin and env_subset must also match.
        return self._stdin_matches(invocation, recording) and (
            self._matching_env_pairs(invocation, recording) == len(recording.env_subset)
        )

    @staticmethod
    def _stdin_matches(
        invocation: Invocation,
        recording: RecordedInvocation,
    ) -> bool:
        """Return whether the live stdin equals the recorded stdin."""
        return invocation.stdin == recording.stdin

    @staticmethod
    def _matching_env_pairs(
        invocation: Invocation,
        recording: RecordedInvocation,
    ) -> int:
        """Count recorded env pairs the live environment reproduces."""
        return sum(
            1
            for key, value in recording.env_subset.items()
            if invocation.env.get(key) == value
        )

    @classmethod
    def _env_match_stats(
        cls,
        invocation: Invocation,
        recording: RecordedInvocation,
    ) -> tuple[bool, int, int]:
        """Compute preference stats for a compatible recording.

        Returns a 3-tuple ordered by priority:

        1. Exact stdin match (``True`` is better)
        2. Number of matching env pairs (higher is better)
        3. Size of ``env_subset`` (higher indicates greater specificity)

        Returns
        -------
        tuple[bool, int, int]
            A comparable stats tuple (higher is better).
        """
        return (
            cls._stdin_matches(invocation, recording),
            cls._matching_env_pairs(invocation, recording),
            len(recording.env_subset),
        )

    def find_match(
        self,
        invocation: Invocation,
        candidates: cabc.Iterable[tuple[int, RecordedInvocation]],
    ) -> int | None:
        """Select the best-fit candidate for an invocation.

        The caller supplies the eligible candidates as ``(index, recording)``
        pairs.  The matcher reads them once and holds no consumption state.
        Candidates are filtered by :meth:`matches`, then ranked by a
        lexicographic key: exact stdin match, number of matching environment
        pairs, ``env_subset`` size, and finally the lower ``sequence`` value.
        An exact key tie keeps the candidate encountered first.

        Parameters
        ----------
        invocation : Invocation
            The live invocation to match.
        candidates : collections.abc.Iterable of tuple
            Unconsumed ``(original_index, recording)`` pairs.  Indices may be
            non-contiguous; the matcher returns the supplied index unchanged.

        Returns
        -------
        int | None
            The original index of the best-fit candidate, or ``None`` when no
            candidate is compatible.
        """
        eligible = (
            (index, recording)
            for index, recording in candidates
            if self.matches(invocation, recording)
        )
        best = max(
            eligible,
            key=lambda pair: (
                self._env_match_stats(invocation, pair[1]),
                -pair[1].sequence,
            ),
            default=None,
        )
        return None if best is None else best[0]
