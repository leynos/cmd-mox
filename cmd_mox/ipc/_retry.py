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
import warnings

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


class _Unset:
    """Sentinel type distinguishing an omitted argument from a supplied one."""

    __slots__ = ()


_UNSET: typ.Final[_Unset] = _Unset()


@dc.dataclass(frozen=True, slots=True, init=False)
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
        Fractional randomisation of each delay, in the inclusive range from
        ``0.0`` (no jitter) to ``1.0`` (up to twice the base delay). Must be
        finite.
    """

    attempts: int = _DEFAULT_CONNECT_RETRIES
    backoff: float = _DEFAULT_CONNECT_BACKOFF
    jitter: float = _DEFAULT_CONNECT_JITTER

    def __init__(
        self,
        attempts: int | _Unset = _UNSET,
        backoff: float = _DEFAULT_CONNECT_BACKOFF,
        jitter: float = _DEFAULT_CONNECT_JITTER,
        *,
        retries: int | _Unset = _UNSET,
    ) -> None:
        """Build a validated retry configuration.

        Parameters
        ----------
        attempts:
            Total number of attempts permitted, defaulting to three.
        backoff:
            Base delay between attempts in seconds, defaulting to 0.05.
        jitter:
            Fractional randomisation of each delay, defaulting to 0.2.
        retries:
            Deprecated alias for *attempts*, removed in 0.4.0.

        Raises
        ------
        TypeError
            If *attempts* and *retries* are both supplied, or a field has the
            wrong type.
        ValueError
            If a field is outside its documented range.
        """  # ruff: ignore[docstring-extraneous-exception] - the validators raise these caller-visible failures
        if attempts is not _UNSET and retries is not _UNSET:
            msg = (
                "RetryConfig() accepts either 'attempts' or the deprecated "
                "'retries', not both"
            )
            raise TypeError(msg)
        if retries is not _UNSET:
            warnings.warn(
                "RetryConfig(retries=...) is deprecated; use "
                "RetryConfig(attempts=...) instead. The keyword will be "
                "removed in 0.4.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            attempts = retries
        if isinstance(attempts, _Unset):
            resolved_attempts = _DEFAULT_CONNECT_RETRIES
        else:
            resolved_attempts = attempts
        # Assign before validating so the final object is built once, with the
        # frozen dataclass contract intact even if a validator raises.
        object.__setattr__(self, "attempts", resolved_attempts)
        object.__setattr__(self, "backoff", backoff)
        object.__setattr__(self, "jitter", jitter)
        validate_retry_attempts(resolved_attempts)
        validate_retry_backoff(backoff)
        validate_retry_jitter(jitter)

    @property
    def retries(self) -> int:
        """The deprecated alias for :attr:`attempts`.

        Returns
        -------
        int
            The configured attempt limit.

        Warns
        -----
        DeprecationWarning
            Always; use :attr:`attempts` instead. The alias is removed in
            0.4.0.
        """
        warnings.warn(
            "RetryConfig.retries is deprecated; use RetryConfig.attempts "
            "instead. The property will be removed in 0.4.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.attempts


@dc.dataclass(slots=True)
class _RetryStrategy:
    """Hooks that observe and gate one retry sequence.

    Attributes
    ----------
    on_failure:
        Called with the zero-based index of the attempt that failed and the
        exception it raised, before the retry decision is made. Use it for
        bounded logging; it observes the failure rather than consuming it.
    should_retry:
        Called with the failure, the zero-based attempt index and the total
        attempt count, and returns whether another attempt may run. It can
        narrow which failures are retried but cannot extend the attempt
        limit: the final attempt always re-raises. ``None`` retries every
        failure until that limit.
    sleep:
        Waits for the delay from :func:`_calculate_retry_delay`, defaulting to
        :func:`time.sleep`. Tests inject a recorder here.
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

    Never shorter than :data:`_MIN_RETRY_SLEEP`. *uniform* draws the jitter
    factor, so a caller can inject a seeded or recording source instead of
    replacing the process-wide :mod:`random` module.

    Returns
    -------
    float
        The bounded, optionally jittered retry delay in seconds.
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

    The callable receives the 0-based attempt index. When provided, the
    strategy's ``on_failure`` runs on every raised exception (e.g., for
    logging). The strategy's ``should_retry`` decides whether to try again,
    defaulting to retrying until the configured maximum attempts. The delay
    between attempts is calculated from ``retry_config.backoff`` and
    ``retry_config.jitter`` using :func:`_calculate_retry_delay`, and the wait
    is performed via ``strategy.sleep`` (defaulting to :func:`time.sleep` when
    *strategy* is ``None``).

    Returns
    -------
    T
        The value returned by the first successful invocation of ``func``.

    Notes
    -----
    When the attempts run out, the last exception ``func`` raised propagates
    unchanged, so callers can still catch the specific error they expect.
    """
    max_attempts = retry_config.attempts
    strat = strategy if strategy is not None else _RetryStrategy()

    attempt = 0
    while True:
        try:
            return func(attempt)
        except Exception as exc:  # ruff: ignore[blind-except] - generic retry helper: *func* is caller-supplied and may raise anything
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
