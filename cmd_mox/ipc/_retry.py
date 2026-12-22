"""Retry policy and backoff helpers shared by the IPC client transports.

Connection attempts against a Unix socket or a named pipe fail transiently:
the server may still be starting, or every pipe instance may be busy. This
module owns the policy data and the retry loop, while the transports supply
the attempt callable and the logging hook.
"""

from __future__ import annotations

import dataclasses as dc
import random
import time
import typing as typ

from cmd_mox._validators import (
    validate_retry_attempts,
    validate_retry_backoff,
    validate_retry_jitter,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_DEFAULT_CONNECT_RETRIES: typ.Final[int] = 3
_DEFAULT_CONNECT_BACKOFF: typ.Final[float] = 0.05
_DEFAULT_CONNECT_JITTER: typ.Final[float] = 0.2
_MIN_RETRY_SLEEP: typ.Final[float] = 0.001


@dc.dataclass(frozen=True, slots=True)
class RetryConfig:
    """Immutable configuration for one bounded retry sequence.

    Attributes
    ----------
    attempts:
        Total number of attempts permitted, not the number of retries after
        the first failure: ``attempts=3`` allows three calls of the retried
        operation. Must be at least one.
    backoff:
        Base delay between attempts in seconds. Attempt *n* (zero-based)
        waits ``backoff * (n + 1)`` before jitter is applied, and never less
        than :data:`_MIN_RETRY_SLEEP`. Must be finite and non-negative.
    jitter:
        Fractional randomization of each delay, in the inclusive range from
        ``0.0`` (no jitter) to ``1.0`` (up to twice the base delay). Must be
        finite.

    Raises
    ------
    TypeError
        If a field has the wrong type.
    ValueError
        If ``attempts`` is less than one, or ``backoff``/``jitter`` is negative
        or not finite.

    Examples
    --------
    ``RetryConfig(attempts=3, backoff=0.0, jitter=0.0)`` retries twice at once.
    ``RetryConfig()`` uses three attempts, 0.05 s backoff, 0.2 jitter.
    """

    attempts: int = _DEFAULT_CONNECT_RETRIES
    backoff: float = _DEFAULT_CONNECT_BACKOFF
    jitter: float = _DEFAULT_CONNECT_JITTER

    def __post_init__(self) -> None:
        """Validate the retry fields as soon as the value is built.

        Raises
        ------
        TypeError
            If a field has the wrong type.
        ValueError
            If a field is outside its documented range.
        """  # ruff: ignore[extraneous-docstring-exception] - the validators raise these caller-visible failures
        validate_retry_attempts(self.attempts)
        validate_retry_backoff(self.backoff)
        validate_retry_jitter(self.jitter)


@dc.dataclass(slots=True)
class _RetryStrategy:
    """Hooks that observe and gate one retry sequence.

    Parameters
    ----------
    on_failure:
        Called with the zero-based index of the attempt that failed and the
        exception it raised, before the retry decision is made. Use it for
        bounded logging; it observes the failure rather than consuming it.
    should_retry:
        ``should_retry(exc, attempt, max_attempts) -> bool``, called with the
        failure, the zero-based attempt index, and the total attempt count. It
        returns whether another attempt may run. It can narrow which failures
        are retried but cannot extend the attempt limit: the final attempt
        always re-raises, so a predicate that only classifies the exception
        never replaces the operation's own final error with a synthetic loop
        error. ``None`` retries every failure until that limit.
    sleep:
        Waits for the delay from :func:`_calculate_retry_delay`, defaulting to
        :func:`time.sleep`. Tests inject a recorder here.

    Attributes
    ----------
    on_failure:
        The failure observer, or ``None``.
    should_retry:
        The retry predicate, or ``None`` to retry every failure.
    sleep:
        The wait callable.

    Examples
    --------
    ``_RetryStrategy(should_retry=lambda exc, att, mx: isinstance(exc, OSError))``
    ``_RetryStrategy(sleep=sleeps.append)``
    """

    on_failure: cabc.Callable[[int, Exception], None] | None = None
    should_retry: cabc.Callable[[Exception, int, int], bool] | None = None
    sleep: cabc.Callable[[float], None] = time.sleep


def _calculate_retry_delay(
    attempt: int,
    backoff: float,
    jitter: float,
    *,
    uniform: cabc.Callable[[float, float], float] = random.uniform,  # ruff: ignore[suspicious-non-cryptographic-random-usage] - non-cryptographic jitter for retry backoff
) -> float:
    """Return the sleep delay for a 0-based *attempt*.

    The base delay is ``backoff * (attempt + 1)``, so the first retry waits one
    *backoff* and each later retry waits one more. When *jitter* is non-zero the
    base is scaled by a uniform factor drawn from ``[1 - jitter, 1 + jitter]``,
    spreading retries that would otherwise fire together. The result is never
    shorter than :data:`_MIN_RETRY_SLEEP`.

    Parameters
    ----------
    attempt:
        Zero-based index of the failed attempt.
    backoff:
        Base delay between attempts in seconds.
    jitter:
        Fractional randomization of the delay, from ``0.0`` (none) to ``1.0``
        (up to twice the base).
    uniform:
        Jitter source taking an inclusive ``(low, high)`` range. Injected so a
        caller can supply a seeded or recording source instead of replacing the
        process-wide :mod:`random` module.

    Returns
    -------
    float
        The bounded, optionally jittered retry delay in seconds.

    Examples
    --------
    ``_calculate_retry_delay(0, 0.05, 0.0)`` returns ``0.05``.
    ``_calculate_retry_delay(2, 0.05, 0.0)`` returns ``0.15``.
    """
    delay = backoff * (attempt + 1)
    if jitter:
        # Randomise the linear backoff within the jitter bounds to avoid
        # thundering herds if many clients retry simultaneously.
        factor = uniform(1.0 - jitter, 1.0 + jitter)
        delay *= factor
    return max(delay, _MIN_RETRY_SLEEP)


@dc.dataclass(slots=True)
class _RetryContext:
    """Carry the attempt state and retry policy through one retry decision."""

    attempt: int
    max_attempts: int
    retry_config: RetryConfig
    strategy: _RetryStrategy


def _handle_retry_failure(
    exc: Exception,
    context: _RetryContext,
    *,
    uniform: cabc.Callable[[float, float], float],
) -> float:
    """Process a failure from a retry attempt and return the backoff delay.

    Raises *exc* when no further retries should be attempted.

    Returns
    -------
    float
        The delay before the next retry attempt.
    """
    if context.strategy.on_failure is not None:
        context.strategy.on_failure(context.attempt, exc)

    # The attempt limit is a hard stop. A predicate that only classifies the
    # exception (``isinstance(exc, ConnectionError)``, say) cannot know when
    # the attempts run out, so it must not be allowed to replace the final
    # operation failure with a synthetic loop error.
    if context.attempt >= context.max_attempts - 1:
        raise

    retry_decider = context.strategy.should_retry or (
        lambda _exc, att, maximum: att < maximum - 1
    )
    if not retry_decider(exc, context.attempt, context.max_attempts):
        raise

    return _calculate_retry_delay(
        context.attempt,
        context.retry_config.backoff,
        context.retry_config.jitter,
        uniform=uniform,
    )


def _retry_with_backoff[T](
    func: cabc.Callable[[int], T],
    *,
    retry_config: RetryConfig,
    strategy: _RetryStrategy | None = None,
    uniform: cabc.Callable[[float, float], float] = random.uniform,  # ruff: ignore[suspicious-non-cryptographic-random-usage] - non-cryptographic jitter for retry backoff
) -> T:
    """Execute *func* until it succeeds or retries are exhausted.

    Parameters
    ----------
    func:
        Operates one attempt and receives the zero-based attempt index. Its
        return value ends the sequence; an exception starts the retry decision.
    retry_config:
        Attempt limit, base backoff, and jitter. ``attempts`` counts total
        calls, not retries after the first failure.
    strategy:
        Optional hooks. ``on_failure`` runs on every raised exception before
        the retry decision, ``should_retry`` decides whether to try again, and
        ``sleep`` performs the wait. ``None`` retries every failure and sleeps
        with :func:`time.sleep`.
    uniform:
        Jitter source passed to :func:`_calculate_retry_delay`.

    Returns
    -------
    T
        The value returned by the first successful invocation of ``func``.

    Notes
    -----
    When the attempt limit is reached, or ``should_retry`` declines to
    continue, the last exception ``func`` raised propagates unchanged; it is
    the operation's own exception rather than a wrapper, so callers can still
    catch the specific error they expect. A failure on the final attempt
    re-raises at once rather than sleeping once more, and ``should_retry``
    cannot extend the attempt limit: a predicate that only classifies the
    exception still cannot replace that final error with a synthetic loop
    error.

    Examples
    --------
    ``_retry_with_backoff(attempt_fn, retry_config=RetryConfig(attempts=3))``
    """
    max_attempts = retry_config.attempts
    strat = strategy if strategy is not None else _RetryStrategy()

    attempt = 0
    while True:
        try:
            return func(attempt)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - generic retry helper: *func* is caller-supplied and may raise anything
            context = _RetryContext(
                attempt=attempt,
                max_attempts=max_attempts,
                retry_config=retry_config,
                strategy=strat,
            )
            strat.sleep(_handle_retry_failure(exc, context, uniform=uniform))
            # ``_handle_retry_failure`` raises on the final attempt, so the
            # counter never passes ``max_attempts``.
            attempt += 1


__all__ = ["RetryConfig"]
