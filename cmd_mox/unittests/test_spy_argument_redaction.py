"""Spy assertion diagnostics mask credential-bearing arguments."""

from __future__ import annotations

import pytest

from cmd_mox.domain import REDACTED_VALUE
from cmd_mox.unittests._spy_helpers import create_spy_with_invocation


class TestSpyArgumentRedaction:
    """Spy assertion messages mask credential-bearing arguments."""

    def test_assert_called_with_redacts_sensitive_arguments(self) -> None:
        """Different raw secrets render identically but still fail the assertion."""
        spy = create_spy_with_invocation("curl", ["--token", "actual-secret"], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("--token", "expected-secret")

        message = str(exc.value)
        assert "actual-secret" not in message, "Recorded argument leaked"
        assert "expected-secret" not in message, "Expected argument leaked"
        assert message == (
            "'curl' called with args ('--token', "
            f"'{REDACTED_VALUE}'), expected ('--token', '{REDACTED_VALUE}')"
        ), "both argument tuples must keep their shape and mask the values"
        assert spy.invocations[0].args == ["--token", "actual-secret"], (
            "assert_called_with mutated the recorded invocation"
        )

    @pytest.mark.parametrize(
        ("actual_option", "expected_option"),
        [("--token", "--output"), ("--output", "--token")],
        ids=["actual-option-sensitive", "expected-option-sensitive"],
    )
    def test_assert_called_with_masks_shared_value_under_different_options(
        self, actual_option: str, expected_option: str
    ) -> None:
        """Each tuple's option names mask the other tuple at that position."""
        spy = create_spy_with_invocation(
            "curl", [actual_option, "shared-secret"], "", {}
        )

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with(expected_option, "shared-secret")

        message = str(exc.value)
        assert "shared-secret" not in message, "Shared credential leaked"
        assert message == (
            f"'curl' called with args ('{actual_option}', "
            f"'{REDACTED_VALUE}'), expected ('{expected_option}', "
            f"'{REDACTED_VALUE}')"
        ), "the shared value must be masked under either option name"

    @pytest.mark.parametrize(
        ("actual_option", "expected_option"),
        [("--output", "--token"), ("--token", "--output")],
        ids=["actual-option-sensitive", "expected-option-sensitive"],
    )
    def test_assert_called_with_masks_partially_redacted_value_whole(
        self, actual_option: str, expected_option: str
    ) -> None:
        """An opposite-sensitive position masks a partly redacted argument whole."""
        value = "https://alice:url-password@example.test/opaque-token"
        spy = create_spy_with_invocation("curl", [actual_option, value], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with(expected_option, value)

        message = str(exc.value)
        assert "url-password" not in message, "URL userinfo leaked"
        assert "opaque-token" not in message, "URL path suffix leaked"
        assert "https://" not in message, "the whole argument should be masked"
        assert message.count(REDACTED_VALUE) >= 2, "both tuples must be masked"

    def test_assert_called_with_masks_raw_value_ending_with_mask_token(
        self,
    ) -> None:
        """A raw value that merely ends with the token is not exempt."""
        value = "credential-prefix<redacted>"
        spy = create_spy_with_invocation("curl", ["--output", value], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("--token", value)

        message = str(exc.value)
        assert "credential-prefix" not in message, "Raw prefix leaked"
        assert message.count(REDACTED_VALUE) >= 2, "both tuples must be masked"

    def test_assert_called_with_masks_url_with_redacted_query_whole(self) -> None:
        """A URL ending in a redacted query value is not an inline key form."""
        value = "https://example.invalid/opaque-token?%74oken=opaque"
        spy = create_spy_with_invocation("curl", ["--output", value], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("--token", value)

        message = str(exc.value)
        assert "opaque" not in message, "URL path or query value leaked"
        assert "https://" not in message, "the whole argument should be masked"
        assert message.count(REDACTED_VALUE) >= 2, "both tuples must be masked"

    def test_assert_called_with_masks_non_identifier_inline_key_content(
        self,
    ) -> None:
        """Text before ``=`` is retained only when it is a real key name."""
        value = "token-live-ABC=opaque"
        spy = create_spy_with_invocation("curl", ["--label", value], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("--token", value)

        message = str(exc.value)
        assert "token-live-ABC" not in message, "Embedded key-like content leaked"
        assert "opaque" not in message, "Embedded value leaked"
        assert message.count(REDACTED_VALUE) >= 2, "both tuples must be masked"

    def test_assert_called_with_masks_opaque_assignment_prefix(self) -> None:
        """An opaque credential that looks like an assignment is masked whole."""
        value = "secretAB1w=="
        spy = create_spy_with_invocation("curl", ["--value", value], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("--token", "different")

        message = str(exc.value)
        assert "secretAB1w" not in message, "Credential prefix leaked"
        assert message.count(REDACTED_VALUE) >= 2, "both tuples must be masked"

    def test_assert_not_called_redacts_sensitive_arguments(self) -> None:
        """assert_not_called masks a credential in the last recorded arguments."""
        spy = create_spy_with_invocation("curl", ["--token", "last-secret"], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_not_called()

        message = str(exc.value)
        assert "last-secret" not in message, "Recorded argument leaked"
        assert f"last args=['--token', '{REDACTED_VALUE}']" in message, (
            "the last arguments must keep their list shape and mask the value"
        )
        assert spy.invocations[0].args == ["--token", "last-secret"], (
            "assert_not_called mutated the recorded invocation"
        )

    def test_assert_called_with_redacts_singleton_argument_tuple(self) -> None:
        """A one-element argument tuple keeps its trailing comma when redacted."""
        spy = create_spy_with_invocation("deploy", ["PGPASSWORD=actual-secret"], "", {})

        with pytest.raises(AssertionError) as exc:
            spy.assert_called_with("PGPASSWORD=expected-secret")

        message = str(exc.value)
        assert "actual-secret" not in message, "Recorded argument leaked"
        assert "expected-secret" not in message, "Expected argument leaked"
        assert f"args ('{REDACTED_VALUE}',)" in message, (
            "a singleton tuple must retain its comma"
        )
        assert f"expected ('{REDACTED_VALUE}',)" in message, (
            "the expected singleton must also be masked whole"
        )
