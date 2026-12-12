"""Behavioural tests for CmdMox controller using pytest-bdd."""

from __future__ import annotations

import typing as typ
from pathlib import Path

import pytest
from pytest_bdd import scenario

from cmd_mox.errors import (
    UnexpectedCommandError,
    UnfulfilledExpectationError,
    VerificationError,
)

pytestmark = [pytest.mark.requires_unix_sockets]

if typ.TYPE_CHECKING:  # pragma: no cover - used only for typing
    from cmd_mox.environment import EnvironmentManager


FEATURES_DIR = Path(__file__).resolve().parent.parent / "features"

_ERROR_TYPES: dict[str, type[VerificationError]] = {
    "UnexpectedCommandError": UnexpectedCommandError,
    "UnfulfilledExpectationError": UnfulfilledExpectationError,
    "VerificationError": VerificationError,
}


class ReplayInterruptionState(typ.TypedDict):
    """Capture cleanup details after replay fails to start."""

    shim_dir: Path
    socket_path: Path
    manager_active: EnvironmentManager | None


from tests.steps import *  # ruff: ignore[undefined-local-with-import-star, module-import-not-at-top-of-file] - pytest-bdd registers step definitions through star imports; it sits after this module's own definitions so the star import cannot shadow them


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay-backed spy consumes duplicate recordings in order",
)
def test_replay_spy_consumes_duplicate_recordings() -> None:
    """Duplicate recordings are served in sequence order through the shim."""


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "exhausted strict replay fails the shim run but not verification",
)
def test_exhausted_strict_replay_fails_the_shim_only() -> None:
    """A strict miss exits 1 with a message while verification still passes."""


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "strict replay miss redacts sensitive arguments",
)
def test_strict_replay_miss_redacts_sensitive_arguments() -> None:
    """A strict replay miss masks a credential in its stderr diagnostic."""


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "corrupt replay fixture is rejected when configuring the spy",
)
def test_corrupt_replay_fixture_rejected_at_setup() -> None:
    """A schema-invalid fixture fails when the spy is configured."""


@scenario(str(FEATURES_DIR / "controller.feature"), "stubbed command execution")
def test_stubbed_command_execution() -> None:
    """Stubbed command returns expected output."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "shim forwards stdout stderr and exit code",
)
def test_shim_forwards_streams() -> None:
    """Shim applies server provided stdout, stderr, and exit code."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "shim merges environment overrides across invocations",
)
def test_shim_merges_env_overrides() -> None:
    """Shim persists environment overrides between invocations."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "register command repairs broken shims during replay",
)
def test_register_command_repairs_broken_shims() -> None:
    """register_command recreates broken symlinks while replaying."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "mocked command execution")
def test_mocked_command_execution() -> None:
    """Mocked command returns expected output."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "spy records invocation")
def test_spy_records_invocation() -> None:
    """Spy records command invocation."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay-backed spy serves recorded response",
)
def test_replay_backed_spy_serves_recorded_response() -> None:
    """Replay-backed spies should return fixture responses at runtime."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay-backed spy applies expectation environment",
)
def test_replay_backed_spy_applies_expectation_environment() -> None:
    """Replay-backed spies should still enforce and record expectation env."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay-backed spy fails verification when fixture recordings remain unused",
)
def test_replay_backed_spy_fails_verification_with_unused_fixture() -> None:
    """Replay-backed spies should fail verification if fixture entries are unused."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "body exception carries the suppressed verification failure",
)
def test_body_exception_carries_verification_failure() -> None:
    """A with-block error carries the suppressed verification failure note."""


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "strict replay mismatch fails during invocation handling",
)
def test_strict_replay_mismatch_fails_during_invocation_handling() -> None:
    """Strict replay mismatches should fail at invocation time."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "fuzzy replay mismatch falls back to spy response before verify-time failure",
)
def test_fuzzy_replay_mismatch_falls_back_before_verify_failure() -> None:
    """Fuzzy replay falls back at runtime, then fails verification if unused."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "spy assertion helpers")
def test_spy_assertion_helpers() -> None:
    """Spy exposes assert_called helpers."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "spy assertion on a mock is a usage error",
)
def test_spy_assertion_on_mock_is_a_usage_error() -> None:
    """A spy assertion on a mock reports a usage error."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "spy explicit call count is verified",
)
def test_spy_explicit_call_count_is_verified() -> None:
    """A spy honours an explicit times() count during verification."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "spy explicit call count under-count fails verification",
)
def test_spy_explicit_call_count_under_count_fails_verification() -> None:
    """A spy with too few calls fails verification."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "spy explicit call count over-count fails verification",
)
def test_spy_explicit_call_count_over_count_fails_verification() -> None:
    """A spy with too many calls fails verification."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "journal preserves invocation order"
)
def test_journal_preserves_order() -> None:
    """Journal records commands in order."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "times alias maps to times_called")
def test_times_alias_maps_to_times_called() -> None:
    """times() and times_called() behave identically in the DSL."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "zero-count mock is not invoked")
def test_zero_count_mock_is_not_invoked() -> None:
    """A zero-count mock passes verification when never invoked."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "zero-count mock is invoked once")
def test_zero_count_mock_is_invoked_once() -> None:
    """A zero-count mock fails verification when invoked once."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "invalid spy count is rejected and leaves the spy permissive",
)
def test_invalid_spy_count_is_rejected_and_leaves_the_spy_permissive() -> None:
    """An invalid spy count raises and the spy keeps accepting any call count."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "context manager usage")
def test_context_manager_usage() -> None:
    """CmdMox works within a ``with`` block."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "replay cleanup handles interrupts")
def test_replay_cleanup_handles_interrupts() -> None:
    """Replay interruption should tear down the environment."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay is idempotent during replay phase",
)
def test_replay_is_idempotent_during_replay_phase() -> None:
    """Repeated replay() calls should be safe once replay is active."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "stub runs dynamic handler")
def test_stub_runs_dynamic_handler() -> None:
    """Stub executes a custom handler."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "ordered mocks match arguments")
def test_ordered_mocks_match_arguments() -> None:
    """Mocks enforce argument matching and ordering."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "ordering configured through the expectation object",
)
def test_ordering_configured_through_the_expectation_object() -> None:
    """Ordering set directly on an expectation is enforced at verification."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "environment variables can be injected"
)
def test_environment_injection() -> None:
    """Stub applies environment variables to the shim."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "passthrough spy merges expectation environment",
)
def test_passthrough_spy_merges_expectation_env() -> None:
    """Passthrough spies merge expectation and invocation environments."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "passthrough spy executes real command"
)
def test_passthrough_spy() -> None:
    """Spy runs the real command while recording."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "run a command with a double-quoted operand",
)
def test_run_command_with_double_quoted_operand() -> None:
    """A double-quoted operand inside the argument list stays one argument."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "explicitly counted passthrough spy is satisfied by a real call",
)
def test_counted_passthrough_spy() -> None:
    """An explicit count is satisfied by a real passthrough call."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "passthrough spy handles missing command"
)
def test_passthrough_spy_missing_command() -> None:
    """Spy reports an error when the real command is absent."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "passthrough spy handles permission error"
)
def test_passthrough_spy_permission_error() -> None:
    """Spy records permission errors from the real command."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "passthrough spy handles timeout")
def test_passthrough_spy_timeout() -> None:
    """Spy records timeouts from the real command."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "mock matches arguments with comparators",
)
def test_mock_matches_arguments_with_comparators() -> None:
    """Mocks can use comparator objects for flexible argument matching."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "replay fails when environment disappears during startup",
)
def test_replay_fails_when_environment_disappears() -> None:
    """Replay reports missing environment state when it vanishes mid-startup."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "comparator argument count mismatch is reported",
)
def test_comparator_argument_count_mismatch() -> None:
    """Mismatch counts are surfaced when comparator expectations differ."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "comparator matchers missing results in mismatch",
)
def test_comparator_matchers_missing_results_in_mismatch() -> None:
    """Missing matcher lists cause verification to fail gracefully."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "journal captures invocation details"
)
def test_journal_captures_invocation_details() -> None:
    """Journal records full invocation details."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "journal prunes excess entries")
def test_journal_prunes_excess_entries() -> None:
    """Journal drops older entries beyond configured size."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "bounded journal still reports an evicted unexpected command",
)
def test_bounded_journal_reports_evicted_unexpected_command() -> None:
    """Verification still reports an unexpected call evicted from the journal."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"), "invalid max journal size is rejected"
)
def test_invalid_max_journal_size_is_rejected() -> None:
    """Controller rejects non-positive journal size."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification reports unexpected invocation details",
)
def test_verification_reports_unexpected_invocation_details() -> None:
    """Verification errors include details for unexpected invocations."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification redacts sensitive environment values",
)
def test_verification_redacts_sensitive_environment_values() -> None:
    """Verification errors should redact sensitive environment variables."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification redacts sensitive arguments",
)
def test_verification_redacts_sensitive_arguments() -> None:
    """Verification errors mask credential-bearing arguments."""


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification redacts segment-sensitive PWD environment values",
)
def test_verification_redacts_pwd_segment_environment_values() -> None:
    """Verification errors mask PWD-segment keys the substring pass missed."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification redacts segment-sensitive KEY environment values",
)
def test_verification_redacts_key_segment_environment_values() -> None:
    """Verification errors mask KEY-segment keys the substring pass missed."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "environment conflicts mask sensitive invocation values",
)
def test_environment_conflicts_mask_sensitive_invocation_values() -> None:
    """Conflict errors mask secrets while keeping the key and wording visible."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "verification reports missing invocations",
)
def test_verification_reports_missing_invocations() -> None:
    """Verification errors highlight unfulfilled expectations."""
    pass


@scenario(str(FEATURES_DIR / "controller.feature"), "commands can be used in pipelines")
def test_commands_can_be_used_in_pipelines() -> None:
    """CmdMox supports piped shell commands by mocking each tool."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "mismatched mock call is answered before deferred verification fails",
)
def test_mismatched_mock_call_defers_failure_to_verify() -> None:
    """A mismatched mock call is answered, then reported by verification."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "fail-fast rejects a mismatched mock call at invocation time",
)
def test_fail_fast_rejects_mismatched_mock_call() -> None:
    """A fail-fast mock rejects a mismatch without using its response."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "fail-fast rejection redacts sensitive arguments",
)
def test_fail_fast_rejection_redacts_sensitive_arguments() -> None:
    """A fail-fast rejection does not echo the credential on stderr."""
    pass


@scenario(
    str(FEATURES_DIR / "controller.feature"),
    "fail-fast mock still answers a matching call",
)
def test_fail_fast_mock_answers_matching_call() -> None:
    """Fail-fast leaves matching mock calls unchanged."""
    pass
