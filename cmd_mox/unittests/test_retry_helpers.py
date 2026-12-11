"""Unit tests for retry/backoff helpers."""

from __future__ import annotations

import dataclasses as dc
import types
from unittest import mock

import pytest

from cmd_mox.ipc import client as client_module
from cmd_mox.ipc._retry import _MIN_RETRY_SLEEP
from cmd_mox.ipc.client import (
    RetryConfig,
    _calculate_retry_delay,
    _retry_with_backoff,
    _RetryStrategy,
)


def test_retry_config_validates_inputs() -> None:
    """RetryConfig should reject invalid values eagerly."""
    with pytest.raises(ValueError, match="attempts must be >= 1"):
        RetryConfig(attempts=0)
    with pytest.raises(ValueError, match="backoff must be >= 0 and finite"):
        RetryConfig(backoff=-1)
    with pytest.raises(ValueError, match="jitter must be between 0 and 1"):
        RetryConfig(jitter=2.0)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1.5, id="float"),
        pytest.param("3", id="str"),
        pytest.param(None, id="none"),
        pytest.param(True, id="bool"),
    ],
)
def test_retry_config_rejects_non_integer_attempts(value: object) -> None:
    """RetryConfig should reject non-integer attempt counts eagerly."""
    with pytest.raises(TypeError, match=r"^attempts must be an integer$"):
        RetryConfig(attempts=value)  # type: ignore[arg-type, ty:invalid-argument-type] - the test deliberately supplies non-integer attempt counts


def test_retry_config_is_frozen() -> None:
    """A constructed retry policy cannot be mutated."""
    config = RetryConfig()

    with pytest.raises(dc.FrozenInstanceError):
        config.attempts = 5  # type: ignore[misc, ty:invalid-assignment] - the test proves the frozen contract


def test_retry_config_accepts_the_deprecated_retries_keyword() -> None:
    """The old keyword still sets attempts, with a deprecation warning."""
    with pytest.warns(DeprecationWarning, match="attempts"):
        config = RetryConfig(retries=4)

    assert config.attempts == 4, "the deprecated keyword did not set attempts"


def test_retry_config_deprecated_retries_property_warns() -> None:
    """The old read-only property still returns attempts and warns."""
    config = RetryConfig(attempts=2)

    with pytest.warns(DeprecationWarning, match="attempts"):
        assert config.retries == 2, "the deprecated property changed the value"


def test_retry_config_rejects_attempts_and_retries_together() -> None:
    """Supplying both spellings is ambiguous and must fail."""
    with pytest.raises(TypeError, match="not both"):
        RetryConfig(attempts=2, retries=2)


def test_retry_config_accepts_positional_fields() -> None:
    """Attempts, backoff, and jitter remain positional."""
    config = RetryConfig(4, 0.1, 0.3)

    assert (config.attempts, config.backoff, config.jitter) == (4, 0.1, 0.3), (
        "positional construction changed"
    )


def test_calculate_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry delay scales linearly, applies jitter, and never drops below the floor."""
    assert _calculate_retry_delay(1, 0.1, 0.0) == pytest.approx(0.2)
    assert _calculate_retry_delay(0, 0.0, 0.0) == _MIN_RETRY_SLEEP, (
        "a zero backoff did not use the minimum retry sleep"
    )
    fake_random = types.SimpleNamespace(uniform=mock.Mock(return_value=1.25))
    monkeypatch.setattr(client_module, "random", fake_random)

    delay = _calculate_retry_delay(0, 1.0, 0.5)

    assert delay == pytest.approx(1.25)
    fake_random.uniform.assert_called_once_with(0.5, 1.5)


def test_retry_with_backoff_retries_then_succeeds() -> None:
    """Helper should retry once and then return the successful value."""
    failures: list[tuple[int, BaseException]] = []
    sleeps: list[float] = []

    def attempt(attempt_idx: int) -> str:
        """Fail the first attempt with OSError, then succeed on later attempts."""
        if attempt_idx == 0:
            raise OSError("temporary")
        return "ok"

    strategy = _RetryStrategy(
        on_failure=lambda attempt_idx, exc: failures.append((attempt_idx, exc)),
        sleep=sleeps.append,
    )

    result = _retry_with_backoff(
        attempt,
        retry_config=RetryConfig(attempts=2, backoff=0.1, jitter=0.0),
        strategy=strategy,
    )

    assert result == "ok"
    assert failures
    assert failures[0][0] == 0
    assert sleeps == [pytest.approx(0.1)]


def test_retry_with_backoff_respects_should_retry() -> None:
    """Non-retryable failures should bubble up immediately."""
    sleeps: list[float] = []
    failures: list[int] = []

    def attempt(_attempt: int) -> str:
        """Raise RuntimeError on every call so the retry policy decides what happens."""
        raise RuntimeError("boom")

    strategy = _RetryStrategy(
        on_failure=lambda attempt_idx, _exc: failures.append(attempt_idx),
        should_retry=lambda _exc, _attempt, _max: False,
        sleep=sleeps.append,
    )

    with pytest.raises(RuntimeError):
        _retry_with_backoff(
            attempt,
            retry_config=RetryConfig(attempts=3, backoff=0.1, jitter=0.0),
            strategy=strategy,
        )

    assert failures == [0]
    assert not sleeps


def test_retry_with_backoff_passes_the_configured_jitter_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry delay must use the configured jitter, not a substitute.

    One example is complete here: the delay is a single arithmetic expression,
    so pinning the jitter bounds passed to ``random.uniform`` and the resulting
    sleep covers every input. A property over jitter values would re-test that
    expression rather than the pass-through this test exists to detect.
    """
    sleeps: list[float] = []

    def attempt(_attempt: int) -> str:
        """Fail every attempt so the backoff delay is observable."""
        raise OSError("temporary")

    strategy = _RetryStrategy(sleep=sleeps.append)

    fake_random = types.SimpleNamespace(uniform=mock.Mock(return_value=1.5))
    monkeypatch.setattr(client_module, "random", fake_random)

    with pytest.raises(OSError, match="temporary"):
        _retry_with_backoff(
            attempt,
            retry_config=RetryConfig(attempts=2, backoff=0.2, jitter=0.5),
            strategy=strategy,
        )

    fake_random.uniform.assert_called_once_with(0.5, 1.5)
    assert sleeps == [pytest.approx(0.3)], "the jitter was not applied to the delay"


def test_retry_with_backoff_reraises_the_final_failure_when_the_policy_retries() -> (
    None
):
    """The attempt limit wins over a predicate that only inspects the error.

    A predicate such as ``isinstance(exc, ConnectionError)`` cannot know when
    the attempts run out, so the helper must stop at the limit itself. Two
    retries are enough to be complete: every exhausted attempt takes the same
    path, so a larger count only lengthens the same linear sleep sequence.
    """
    sleeps: list[float] = []
    failure = OSError("temporary")

    def attempt(_attempt: int) -> str:
        """Fail every attempt so the attempt limit, not the policy, ends the loop."""
        raise failure

    strategy = _RetryStrategy(
        should_retry=lambda _exc, _attempt, _max: True,
        sleep=sleeps.append,
    )

    with pytest.raises(OSError, match="temporary") as excinfo:
        _retry_with_backoff(
            attempt,
            retry_config=RetryConfig(attempts=2, backoff=0.1, jitter=0.0),
            strategy=strategy,
        )

    assert excinfo.value is failure, "the final operation failure was replaced"
    assert sleeps == [pytest.approx(0.1)], (
        "the helper slept after the final attempt instead of re-raising"
    )


def test_retry_with_backoff_reraises_a_single_retryable_failure_without_sleeping() -> (
    None
):
    """A one-attempt policy surfaces the error callers expect to catch."""
    sleeps: list[float] = []
    failure = ConnectionError("server not ready")

    def attempt(_attempt: int) -> str:
        """Fail the only attempt with a retryable error."""
        raise failure

    strategy = _RetryStrategy(
        should_retry=lambda exc, _attempt, _max: isinstance(exc, ConnectionError),
        sleep=sleeps.append,
    )

    with pytest.raises(ConnectionError) as excinfo:
        _retry_with_backoff(
            attempt,
            retry_config=RetryConfig(attempts=1, backoff=0.1, jitter=0.0),
            strategy=strategy,
        )

    assert excinfo.value is failure, "the retryable failure was replaced"
    assert not sleeps, "the helper slept with no attempts left"
