# Developer guide

This guide documents the local development checks for CmdMox. It is the source
of truth for running lint, understanding the current lint baseline, and knowing
where lint policy is configured.

## Proposed Act execution environment

> [!NOTE]
> This section describes a proposal, not current behaviour.
> `ContainerEnvironment` and `ActBinding` are provisional names. No
> implementation exists, the default local environment is unchanged, and
> neither Act nor a container daemon is required to use CmdMox.

[RFC 001](rfcs/rfc-0001-act-execution-environment.md) proposes an opt-in
execution environment that runs command doubles inside an Act job while keeping
expectations, Python callbacks, recording, and verification in the host pytest
controller.
[Roadmap phase 15](roadmap.md#15-container-execution-and-act-integration)
tracks the staged work; it is post-MVP and adds no first-release prerequisite.

The first proposed profile is a same-host Linux pytest process and a local
Linux container daemon sharing the relevant filesystem and kernel. It requires
a relocatable Python launcher bundle, a runner interpreter at or above the
package minimum, and a qualified same-host container runtime. Remote or
VM-backed daemons, Docker actions, nested containers, and multi-job scope
routing are unsupported by that profile and need separate adoption decisions.
PATH interception is not a sandbox.

## Pytest fixture lifecycle

The pytest plugin records failures at both the test-call and fixture
boundaries. Its `pytest_runtest_call` hook wrapper stores call-stage
`KeyboardInterrupt` and `SystemExit` on the test item before pytest finalizes
yield fixtures. This hook is needed because pytest can resume a fixture
generator normally while propagating those interruptions from the test body.

The `cmd_mox` fixture also marks `body_failed` when a `BaseException` escapes
`manager.enter()` or is thrown back through the fixture's `yield`, then
immediately re-raises the same exception. This records setup and fixture
failures without consuming interrupts or worker exits. The fixture retains that
exception and passes it to `_CmdMoxManager.exit()` as `body_exception`.

`pytest_runtest_makereport` stores a failed call-stage exception in
`STASH_CALL_EXCEPTION`, next to the `STASH_CALL_FAILED` boolean. It records
every failed call because `request.getfixturevalue("cmd_mox")` can request the
fixture dynamically without adding it to `item.fixturenames`.
`_CmdMoxManager.exit()` reads and clears the entry at its start, before the
`_entered` check, so the unentered exit path consumes it too.
`pytest_runtest_call` stores the same exception for call-stage
`KeyboardInterrupt` and `SystemExit`, which pytest can propagate before the
reporting hook runs. `pytest_runtest_teardown` deletes any remaining
call-failure entries after fixture teardown, so a failing test that never uses
the fixture does not retain its traceback for the rest of the session.

During teardown, `_CmdMoxManager.exit()` consumes both stash entries and
combines them with `body_failed`. The exception thrown through the fixture wins
over the stashed one because it is the object that will propagate. The manager
suppresses a verification error only when a body or call-stage failure already
exists and controller cleanup succeeds, preserving the original failure. In
that branch it attempts to attach the shared
`cmd_mox.errors.add_verification_failure_note()` note,
`cmd-mox verification also failed: ...`, to the retained exception. Attachment
is best-effort: an exception whose type blocks `__notes__` assignment, such as
a frozen dataclass exception, keeps propagating without the note, with the
attachment failure recorded at debug level. Cleanup errors remain visible as
teardown failures and leave the exception unannotated.

The note text, and the controller's `WARNING` log for the same condition,
include the verification error's message. That message can echo command
arguments, so the disclosure caveat in
[`python-native-command-mocking-design.md`](python-native-command-mocking-design.md)
applies.

### Teardown error formatting

`cmd_mox/_pytest_teardown_errors.py` owns the teardown-error aggregation and
message formatting used by the plugin. `_aggregate_teardown_errors()` labels
verification and cleanup failures, and `_format_teardown_failure()` renders the
single or combined diagnostic that `_CmdMoxManager._handle_teardown_errors()`
passes to `pytest.fail()`. The module is internal and has no public API;
`tests/test_pytest_plugin_formatting.py` tests the helpers directly.

### Controller auto-verification

`CmdMox.__exit__` asks the query `_should_auto_verify()` whether
`verify_on_exit` is enabled and the controller is in `Phase.REPLAY`, then calls
the void command `_auto_verify(exc)`. The command re-raises the verification
failure when no body exception is propagating. When `exc` is set, it instead
attempts the verification-failure note and emits the `WARNING` log; the note
and log therefore appear only on the propagating-exception branch. The query is
phase-only because the decision does not depend on the exception type.

## Lazy package exports

`cmd_mox.__getattr__` keeps optional dependencies out of package import. The
`cmd_mox_fixture` attribute resolves through
`cmd_mox._lazy_exports.load_cmd_mox_fixture()`, which imports
`cmd_mox.pytest_plugin` on first access and raises `RuntimeError`, with the
original `ModuleNotFoundError` as its cause, when pytest is unavailable. The
package caches the callable in its own namespace after the first access.

Any other attribute that is not defined in `cmd_mox` is resolved as a submodule
import (`cmd_mox.<name>`) and cached on success. A missing requested submodule
raises `AttributeError`; a dependency missing from inside an importable
submodule propagates `ModuleNotFoundError`. Unknown names must not acquire an
alias or a warning-only fallback. `tests/test_lazy_exports.py` pins this
contract with a Hypothesis property over unknown identifiers and a parametrized
check over every real submodule.

`cmd_mox.response_policy` is the only import location for `ResponseStrategy`,
`apply_expectation_env`, and `select_response_strategy`.
`cmd_mox.response_strategy` executes their outcome and does not re-export them.

CmdMox 0.3.0-beta2 removes `StubCommand`, `MockCommand`, and `SpyCommand`
without a compatibility window, per issues #404 and #448. Use `CommandDouble`
and compare `double.kind` with `DoubleKind`.

## Fail-fast mock rejection

`CmdMox(fail_fast=True)` answers a mock call that definitely cannot match its
expectation with exit status `1` and a `No mock expectation matches: ...`
diagnostic instead of the configured response. The decision is split across
three helpers so each boundary stays small and testable without a shim.

`Expectation.definite_mismatch_reason()` in `cmd_mox/expectations.py` is the
callback-free check. It reports literal argument inequality, matcher arity
mismatches, unequal literal string matchers, and literal stdin inequality. It
never invokes a predicate or regex matcher, and it never echoes stdin content,
because an early rejection must not run caller-supplied code or disclose
standard input. Predicate matchers, environment constraints, call counts, and
ordering remain verify-time checks, so a call that might still match is never
rejected at invocation time.

`cmd_mox/_mock_rejection.py` owns the response and the bookkeeping.
`rejection_response()` builds the failure response and renders the command line
through `format_invocation_text`, which masks sensitive argument values.
`RejectionLedger` records each rejected call under a lock and keeps it outside
the bounded invocation journal, so `CmdMox.verify()` can still report a
rejected call after the journal has evicted it. Verification reports the
earliest rejection with the stored, already-redacted reason rather than
re-evaluating the matchers.

`cmd_mox/_pytest_flags.py` resolves the fixture settings for one test item.
`resolve_flags()` applies one precedence order to both `fail_fast` and
`auto_lifecycle`: a fixture parameter dictionary override is most specific,
then the marker keyword, then the command-line option, then the ini value.
`CmdMoxFlags` carries the resolved pair. The fixture parameter may be a
boolean, which keeps its historical meaning and configures only
`auto_lifecycle`, or a dictionary keyed by `auto_lifecycle` and `fail_fast`. A
dictionary must name at least one recognized key so a misspelt sole key is not
silently ignored, and otherwise raises `TypeError`; extra keys are ignored once
a recognized key is present. The selected override is validated as a real
`bool`, so a non-boolean fixture parameter or marker keyword raises `TypeError`
rather than being coerced, because `bool("False")` would silently select the
opposite setting. Validation applies to the source that wins: a valid fixture
parameter shadows a non-boolean marker value without an error.

`cmd_mox/_lifecycle_checks.py` holds the precondition checks that the
controller and its lifecycle share. The helpers take the `EnvironmentManager`
explicitly and raise the lifecycle errors, which keeps orchestration in
`cmd_mox/controller.py` and removes the validation detail from it.

The pytest-plugin tests share their runtime stand-ins through
`tests/helpers/pytest_plugin_stubs.py`. `StubConfig` mimics `pytest.Config`
with controllable command-line and ini values, and the remaining stubs stand in
for a fixture request, a `CmdMox` manager, and an exit spy, and
`assert_teardown_sections` and `assert_lifecycle_calls` share the assertions
those tests repeat. The helper keeps the manager test modules inside the
module-size ceiling and gives every test one faithful stand-in for the objects
pytest supplies at runtime. The root `conftest.py` provides a `make_manager`
factory that installs these stubs at the `CmdMox` seam, so a test can build a
manager and assert its lifecycle decisions without starting a controller.

The design rationale, including why fail-fast remains opt-in, is recorded in
[the detailed design](python-native-command-mocking-design.md#91016-opt-in-fail-fast-handling-for-mismatched-mock-calls-2026-11-12).

## Recording fixture schema versions

`FixtureFile.load()` reads the JSON and delegates to `from_dict()`, which
normalizes the version and applies registered migrations. `_CURRENT_VERSION` is
the single source of the current schema version, and `_SCHEMA_VERSION` derives
from it. Canonical versions use three dot-separated ASCII numeric components
without leading zeroes; legacy two-component values must use ASCII digits
(leading zeroes are allowed) and are parsed with `PATCH` set to zero. If the
version is missing, normalization supplies `0.0.0`.

Minor and patch differences within the same major version are tolerated.
Migrations are registered in `_MIGRATIONS` by source major version and chain
older major versions forward. A target records the version its migration
produces, so it stays fixed once registered; only a newly added hop derives its
target from `_CURRENT_VERSION`. The chain, not each migration callable, stamps
the registered target version after every hop. An unsupported higher major
version is rejected with `ValueError`, and a target that does not advance the
major version is a registry misconfiguration. A future major 2 adds only the
`1 -> 2` hop; the fixed `0 -> 1` target keeps a major 0 fixture crossing
`0 -> 1 -> 2` automatically. See the
[schema versions section of the user's guide](users-guide.md#schema-versions)
and the
[detailed versioning design](python-native-command-mocking-design.md#911-versioning-and-forward-compatibility).

### Fixture schema validation helpers

`cmd_mox/record/_schema.py` owns the shared strict-validation helpers used by
the fixture models. It depends only on the standard library, so importing it
cannot create a cycle through `fixture.py` or `scrubber.py`. The models keep
their `from_dict()` constructors: each calls the helpers with its own schema
path and converts the JSON-compatible mapping into the dataclass.

Every message starts with `SCHEMA_ERROR_PREFIX` (`Invalid fixture schema`), and
nested failures name the full path, such as `recordings[0].args[1]` or
`scrubbing_rules[0].applied_to`. `_require_str`, `_require_int`,
`_require_list`, and `_require_mapping` cover scalar and container fields.
`_require_str_list` reports the offending list index, and
`_require_str_mapping` reports the offending key or value. `_optional_str`
accepts an absent key or `null`. `_parse_indexed` applies a model's
`from_dict()` to each object in a schema list while preserving the indexed path.

Validation belongs to deserialization rather than to the dataclass
constructors: direct construction keeps accepting typed Python values, while
`FixtureFile.from_dict()` enforces the JSON schema. See the
[fixture validation policy](python-native-command-mocking-design.md#934-fixture-validation-policy)
for the complete field rules.

## Recording environment provenance

`CmdMox._prepare_passthrough()` validates the expectation environment with
`apply_expectation_env()` and passes that same mapping to
`PassthroughCoordinator.prepare_request(expectation_env=...)`. The coordinator
copies it into a frozen `frozenset` and stores it with the pending request, so
the directive merge and the recording provenance cannot diverge even if
`.with_env()` replaces the expectation mapping concurrently.
`finalize_result()` passes the snapshot to
`RecordingSession.record(explicit_keys=...)`, which forwards it to
`filter_env_subset()`. Snapshotting at preparation makes the recording depend
on the expectation as it was when the request began: a later `.with_env()` call
or an out-of-order completion cannot change which keys an earlier request
records.

Duration measurement reuses that same per-request record rather than a second
map. `prepare_request()` stores a reading from the coordinator's injectable
`duration_clock` beside the explicit-key snapshot, and `finalize_result()`
reads the clock again after removing the entry, so each invocation is timed
from its own start even when results arrive out of order. The elapsed value is
rounded to integer milliseconds and clamped at zero, because
`RecordingSession.record()` rejects a negative `duration_ms` and an injected
clock can move backwards. Neither the passthrough IPC payload nor the shim's
result carries a timing field, so the measurement stays inside the coordinator.

`filter_env_subset()` applies its rules in a fixed order. CmdMox internal keys
(`CMOX_*`, `CMD_MOX_*`) are always excluded. Explicit and allowlisted keys are
then kept, so they override the system-key and sensitive-name exclusions when
present in the environment. Remaining system keys and sensitive names are
dropped, a known command prefix keeps its tool's variables, and everything else
is dropped, including every unrequested variable for a command without a known
prefix.

`PassthroughConfig.extra_env` is a separate merge: it is layered onto the
environment returned to the shim, but its keys are not added to the
explicit-key snapshot and therefore do not become recording provenance. Only
`.with_env()` keys and the session's `env_allowlist` do that.

## Recording session concurrency

`RecordingSession` uses two locks. `_finalize_lock` serializes the whole
finalize sequence — cached-fixture check, state snapshot, save, and cache
assignment — so, when the first save succeeds, concurrent finalizers perform
one write and share one `FixtureFile`. A failed save propagates its exception,
leaves no cached fixture, and allows a later `finalize()` call to retry the
save. `_lock` guards only short in-memory transitions: the lifecycle flags, the
fields of a recording being built, and the append. File I/O never holds
`_lock`, so `record()` and `start()` are not blocked by a slow filesystem.

The lock order is `_finalize_lock` then `_lock`; no path acquires them in the
opposite order. `record()` builds a provisional recording under `_lock`,
releases the lock to run the scrubber, then re-acquires `_lock` to reject a
finalized session, assign the append-order sequence, and append. Running
scrubbers outside the lock is what lets a scrubber call back into the session
without deadlocking, and it makes scrubber thread-safety the implementation's
responsibility; the `Scrubber` protocol documents that contract, including the
ignored provisional sequence and the rule that a raising scrubber consumes no
sequence number.

The reported-rule path keeps the same lock order. `record()` releases `_lock`
to call `scrub_with_rules()` or `scrub()`, then materializes the reported
sequence and normalizes each rule to a plain `ScrubbingRule` copy while the
lock is still free. Normalizing outside the lock means a rule iterator or a
rule subclass hook may call back into the session, and neither can run under a
lock it would need again; a failure stores neither the recording nor its rules.
`record()` then re-acquires `_lock`, rechecks `_finalized`, merges the copied
rules in first-seen order, appends the recording, and commits the rule list in
one critical section. `finalize()` snapshots recordings and rules under `_lock`
and copies only normalized rules, so no subclass code runs there. The
`RuleReportingScrubber` protocol documents this contract.

## Diagnostic redaction

`cmd_mox.domain` owns the diagnostic redaction vocabulary and the helpers that
apply it. The shared classification is `is_sensitive_recording_env_key`;
`mask_env_value` and `mask_env_mapping` apply it to environment values, and
`format_args` applies the argument redactor with the invoked command as
context. The single mask token is `REDACTED_VALUE` (`<redacted>`), so a reader
can recognize a hidden value wherever it appears.

`format_args` is the entry point for structured argument diagnostics. It
accepts any sequence, preserves argument positions, and returns a new list, so
raw expectation and invocation data are never masked in place. It imports
`cmd_mox._argument_redaction` inside the function because that module imports
the domain classifier and token; a module-level import would form a cycle. The
redaction heuristic is deliberately coarse and applies to diagnostic output
only. Matching, arity checks, first-failure indices, predicate call counts,
recording, fixture persistence, and IPC continue to use raw values.

The conflict message, verifier Expected, Actual, and Reason sections, spy
assertions (`assert_called_with` and `assert_not_called`), fail-fast rejection
messages, strict replay misses, unconsumed-recording reports, and
`Invocation.__repr__` all render through these helpers. The comparison
renderers live in `cmd_mox/_argument_diagnostics.py`: `render_argument_side`
selects the opposite tuple for one side of a comparison, and
`render_argument_tuple` produces the redacted tuple representation. A position
that the opposite tuple marks sensitive is replaced entirely by
`REDACTED_VALUE`; no raw prefix from a partially redacted or key-shaped value
is retained. `cmd_mox/_diagnostic_format.py` owns `format_invocation_text`,
which joins a command and its diagnostic-safe arguments and accepts an optional
`safe_args` sequence for a caller that has already masked against an
expectation.

`Expectation._explain_env_mismatch` calls `mask_env_value` for both the
recorded and expected value; `None` stays `None`, so a missing variable remains
distinguishable from a hidden one. `mask_env_mapping` builds a new `dict` in
the input's insertion order, which lets a caller `repr()` it safely without
mutating the invocation or expectation it came from.

Masking happens while the message is formatted: matching still compares raw
values, and recording still stores them. The IPC server forwards `str(exc)`
verbatim to the shim's standard error, so a message is the correct boundary — a
downstream sanitizer cannot pick secrets out of free-form text.

Because the vocabulary is shared with recording subset filtering and argument
redaction, extending it changes those paths too. Record that scope decision in
the design document when the token list or pattern changes.

Known exposures remain out of scope and are documented in the
[design document](python-native-command-mocking-design.md#994-environment-values-in-error-diagnostics):
matcher `repr` output at non-sensitive positions, predicate and handler
callback text, stdin and output stream contents, generated dataclass
representations such as `Response.env`, and asymmetric paired argument lists,
where only one side's option names identify a credential position.

## Recording environment filter

`cmd_mox.record.env_filter.filter_env_subset` chooses the `env_subset` that a
`RecordingSession` persists. It takes the invocation environment, a
case-insensitive command name, and two override keywords, `allowlist` and
`explicit_keys`. Their values are unioned and share one precedence, so the
choice of keyword does not change the result.

The per-key rule order is: drop CmdMox-internal keys (`CMOX_*`, `CMD_MOX_*`);
accept a requested key; drop system and sensitive keys; then apply the command
rule. Most commands match a prefix from `COMMAND_ENV_PREFIXES` (`GIT_*`,
`AWS_*`, and so on). A command listed in `COMMAND_ENV_KEYS` matches exact names
instead, and the entry's empty-set case stays restrictive rather than falling
through to the prefix rule. `go` is the only exact-name command: `GO_ENV_KEYS`
lists the variables documented by `go help environment` and `go doc runtime`,
because a bare `GO` prefix would also capture unrelated names such as
`GOOGLE_CLOUD_PROJECT`. `COMMAND_ENV_KEYS` is a read-only `MappingProxyType`,
so importing code cannot widen the policy at runtime.

The recording session forwards the keys each passthrough request captured
through `.with_env()`: `CmdMox._prepare_passthrough()` snapshots them and
`PassthroughCoordinator.finalize_result()` passes them to
`RecordingSession.record(explicit_keys=...)`. The
[design document](python-native-command-mocking-design.md#933-environment-variable-subset-strategy)
records the rationale, and the
[user's guide](users-guide.md#decide-what-a-recording-keeps) describes the
user-visible rules.

## Argument matcher internals

`cmd_mox.expectations.ArgMatcher` is `str | Callable[[str], bool]`. A literal
string matches by equality; any other matcher must be callable and its result
is coerced with `bool()`. `Expectation.with_matching_args()` validates every
position before it assigns `match_args`, and the conflict check runs first so a
second argument expectation is reported before matcher validation. The
rejection message names the command, zero-based position, and type, and never
includes the invalid matcher's `repr`.

`_matcher_accepts` is the single evaluator used by `_validate_matchers` during
matching and by `_explain_match_args_mismatch` when building a diagnostic.
`explain_mismatch()` reports an arity difference first, then the first position
that rejects its argument. A literal reports `arg[i]=... != ...`; a callable
reports `arg[i]=... failed ...`, and a callable exception reports the exception
class and message. Literal equality cannot raise, so it is reported without the
exception wrapper used for caller-supplied predicates.

Matcher diagnostics mask values at positions the call or expectation marks
sensitive; matcher `repr` output at other positions remains visible. That
exposure is deliberate and belongs to the documented boundary in the
[design document](python-native-command-mocking-design.md#994-environment-values-in-error-diagnostics),
which also lists every structured diagnostic covered by argument redaction.

## Adding a comparator

A comparator is the extension point for argument matching. The contract is
structural rather than hierarchical: `Comparator` in `cmd_mox/comparators.py`
is a `typing.Protocol` with a single `__call__(self, value: str) -> bool`
method, and nothing inherits from it. Any callable that takes one argument
string and returns a truthy value is a comparator, and `with_matching_args()`
accepts it.

The matching rules are worth restating because they decide how a new comparator
behaves:

- One matcher pairs with exactly one argument. The arity must match the call's
  argument count, or the expectation is a mismatch.
- The expression is evaluated with `bool()`, so a comparator may return any
  object with an honest truth value.
- A comparator that raises an `Exception` subclass is treated as a non-match
  during matching. That exception is not propagated out of `matches()`;
  `SystemExit` and `KeyboardInterrupt` are not caught at that boundary.
- During verification, an exception is reported as
  `arg[i]=... predicate <repr> raised <Error>: <message>`, so the failure
  reason names the exception class and message.
- A comparator used at a position the call or expectation marks sensitive is
  masked: the diagnostic keeps only the exception class name, because the
  argument and the matcher `repr` can both carry the secret.
- Fail-fast rejection never invokes a comparator. `definite_mismatch_reason()`
  checks literal arguments, matcher arity, literal matchers, and literal stdin,
  so a comparator must remain pure and free of side effects that the replay
  path depends on.

Built-in comparators derive `__repr__` from `_ReprMixin`, which renders the
class name followed by the public attributes sorted by name. A new comparator
should either follow that convention or provide an explicit `__repr__`.

To add one:

1. Implement the class in `cmd_mox/comparators.py`, with a NumPy-style
   docstring and a `__call__` whose return is a truth value.
2. Add the name to `__all__` in `cmd_mox/comparators.py`, keeping the list
   sorted.
3. Export it from `cmd_mox/__init__.py` by adding it to the comparator import
   and to `__all__`.
4. Document it in `docs/users-guide.md` in both the
   [flexible arguments](users-guide.md#flexible-arguments-with-comparators)
   bullet list and the API reference's `Matchers (comparators)` list, with a
   `tested-example` fence if it needs a worked example. The bullet list
   introduces the built-ins with a count ("CmdMox ships six comparators"), so
   update that number when adding one.
5. Add unit tests to `tests/test_comparators.py` covering the match, the
   non-match, the `repr`, and any exception behaviour.

`tests/test_users_guide_public_api.py` enforces the user's guide half: every
name exported in `cmd_mox.__all__` must appear in backticks inside the
`api-reference` block. The check is presence only, so it verifies that the name
is documented and not that the description is accurate. `Comparator` itself is
deliberately not exported from `cmd_mox`, so a comparator is discovered through
its call signature rather than by importing the protocol.

## Command double internals

`CommandDouble` is a plain class with an explicit `__slots__` tuple. Earlier
releases inherited from a typing-only `_ExpectationProtocol` and a runtime
`_ExpectationProxy` whose `__getattr__` returned a stub. That proxy was a third
copy of the fluent DSL, drifted from `Expectation.with_stdin()`, and defeated
`__slots__`. The concrete methods are now the single definition of the DSL.
When adding or changing a fluent method, update only the method and its
docstring; no mirror protocol exists.

The slots are the complete instance layout. Instances have no `__dict__` and
reject undeclared attributes with `AttributeError`. They also have no
`__weakref__`, so `weakref.ref(double)` raises `TypeError`. Add any new state
to the `__slots__` tuple rather than reintroducing a dict-bearing base class.

`_validate_spy_usage()` raises `TypeError` when `assert_called()`,
`assert_not_called()` or `assert_called_with()` is called on a stub or mock.
`AssertionError` is reserved for an unmet expectation on a spy. The guard is
reachable from user code and covered by tests, so it no longer carries a
`# pragma: no cover` marker.

One runtime DSL keeps the concrete methods visible to type checkers, makes
unknown attributes fail the way Python attributes normally fail, and stops
slots from being quietly bypassed. The user-facing contract is in
[Spies](users-guide.md#spies), and the
[0.3.0 migration guide](v0-3-0-migration-guide.md#6-treat-commanddouble-as-a-plain-class)
covers upgrading existing tests.

## Controller runtime mixins

`cmd_mox/controller.py` owns the public `CmdMox` lifecycle and the
shim-registration and replay-startup path. `_start_ipc_server` remains there so
`cmd_mox.controller.create_shims` remains the patch point used by
`tests/test_replay_error.py`; moving the method would move that seam with it.

Two private mixins hold dispatch and verification mechanics so the expanded
public NumPy docstrings do not push `cmd_mox/controller.py` past the DF12
`max-module-lines = 800` ceiling. Keep each module below that limit when adding
code.

`cmd_mox/_controller_dispatch.py` owns `Phase`, the `_Unset` sentinel, and
`_DispatchRuntime`: invocation dispatch, response selection for regular,
replay-backed, and passthrough doubles, fail-fast rejection recording,
completed-invocation recording, and the bounded-journal decision about
retaining a stub call.

`cmd_mox/_controller_verification.py` owns `_VerificationRuntime`: lifecycle
preconditions, ordered verifier execution and rejected-call reporting,
replay-session consumption checks, and recording-session finalization.

`CmdMox(_DispatchRuntime, _VerificationRuntime)` inherits both mixins. Private
method names are unchanged, so internal callers and tests keep working.

## Coverage ownership

Pull-request CI generates coverage with the ratchet (`with-ratchet: 'true'`)
against the baseline that `coverage-main.yml` writes on pushes to `main`, and
publishes no coverage artefact (`publish-artefact: 'false'`). Nothing a pull
request runs invokes CodeScene, runs `cs-coverage`, receives `CS_ACCESS_TOKEN`,
or names the CodeScene host.

`coverage-main.yml` is the single publisher. It runs on pushes to `main`,
reports whether `CS_ACCESS_TOKEN` is set from a `codescene-token` check step
that binds nothing, passes the secret to the upload action as `access-token`
(never in any `env`, which the composite action hands to its nested steps),
guards the upload on exactly
`steps.codescene-token.outputs.available == 'true' && github.ref == 'refs/heads/main'`,
uploads with `mode: upload`, and declares a concurrency group keyed on the ref
alone that never cancels: GitHub keeps one pending run per group, so triggered
runs (push and dispatch) never overlap and the newest one's coverage lands
last. A manual re-run of an older run is an operator action that republishes
that commit's coverage and baseline until the next push supersedes it. The
uploader pins the CodeScene CLI through its own manifest, so no checksum input
or `CODESCENE_CLI_SHA256` variable is used.

Dependabot automerge merges are made with `GITHUB_TOKEN`, which fires no push
workflow, so they are a known exception: their coverage is published by the
next push to `main`. A dispatch that replaces a pending push leaves the ratchet
baseline one commit behind until the next push, because only a push saves it.
Both are tracked as issue 518 in leynos/shared-actions.

The reason is the call, not the artefact: the CLI talks to CodeScene's API,
whose answers have changed shape and failed every pull request at once, and a
fork cannot read the token anyway. The ratchet applies the same gate from this
repository's own baseline.

### Workflow contracts

`make test-workflow-contracts`, a prerequisite of `make test`, holds the
CodeScene coverage shape over this repository's workflows and local actions by
running `cv005-contracts check`, the shared contract library in
`leynos/shared-actions`, from the full commit named by `CV005_CONTRACTS_REF` in
the Makefile; a fix to the rules is a pin bump. The library reads workflows
with a loader that refuses duplicate keys, follows the pull-request surface
through local `./` and `$/` calls and composite actions, and drives every
clause against breaching fixtures in its own suite, so this repository keeps no
copy of the readers. The repository's parameters are in `.github/cv005.toml`:
its one `[[pairing]]` declares that the pull-request coverage step, which the
Windows smoke leg of the `quality` matrix skips, measures what the publisher
measures, and its `[selection]` pins the publisher's exact inputs, so a change
made to the generators and the uploader together is still a reviewed change.

## Behavioural test gate and pytest-bdd compatibility

The behavioural suite is written with [pytest-bdd][pytest-bdd], which registers
step definitions by reading pytest's fixture manager. That coupling makes an
upgrade of either package a runtime-compatibility question rather than a
resolution question: a lock file can resolve cleanly and still fail every
scenario the first time a step is injected.

That happened with pytest 9.2. pytest 9.2 replaced the fixture manager's
`_arg2fixturedefs` mapping with a node-indexed registry
(`_arg2node2fixturedefs`), and pytest-bdd 9.0.0 still read the removed
attribute. Every BDD module failed at step injection with:

```text
AttributeError: 'FixtureManager' object has no attribute '_arg2fixturedefs'
```

The fix is upstream in [pytest-bdd 9.0.1][pytest-bdd-901], which was published
specifically for pytest 9.2 support
([pytest-dev/pytest-bdd#851][pytest-bdd-851]). CmdMox therefore pins the floor
`pytest-bdd>=9.0.1` in the `dev` dependency group. Do not relax that floor
without checking the same step-injection path.

Two habits follow from this, and they apply to every pytest plugin that reaches
into pytest internals:

- Treat a green `--collect-only` as insufficient evidence. Collection imports
  the module and calls `@scenario`; it does not inject fixtures or execute a
  step, so a plugin incompatibility that breaks every scenario still collects.
- Do not monkeypatch pytest's fixture internals, and do not change CmdMox
  production behaviour, to work around a plugin incompatibility. Pin the fixed
  plugin release instead; a local shim silently rots when the plugin catches up.

### `make bdd`

```bash
make bdd
```

`make bdd` executes a representative set of whole BDD modules in the same locked
`dev` group as the rest of the suite: the record and replay scenarios, the
recording and replay session scenarios, the documentation scenarios, and the
pytest-plugin scenarios. The module list lives in `BDD_MODULES` in the
Makefile. CI runs the target before the coverage step, so an incompatibility
surfaces as one focused failure rather than as one entry among many.

`tests/test_bdd_gate_contract.py` holds the gate to that shape. It asserts the
target names whole modules rather than a directory, carries no collection-only
flag, runs through `uv_gate` in the `dev` group, is ordered before coverage in
`ci.yml`, and that the lock selects a pytest-bdd version above the
compatibility floor. The scenarios themselves are the behavioural evidence; the
contract tests only keep the gate from degenerating into a no-op.

### Injecting the stdin system in a test

`cmd_mox._stdin_system` gathers every operating-system and process operation
used by stdin capture: poller creation, descriptor reads and status queries,
the Windows module and handle lookups, daemon-worker creation, and completion
events. `read_stdin` accepts a `system` keyword that defaults to
`SYSTEM_STDIN`, and `shim._InvocationDependencies` carries the same object as
`stdin_system`, so an invocation can be exercised end to end with a double.

`read_stdin` also accepts an `options` keyword carrying a `_CaptureOptions`
value. It groups the two capture instrumentation seams that are not operating
system operations: `clock`, the monotonic time source used to compute the
deadline, and `on_selected`, an optional observer called with the chosen
strategy before the read starts. Grouping them keeps `read_stdin` at four
arguments while the `system` seam stays explicit. Tests that need a fake clock
or a strategy observer pass
`options=_CaptureOptions(clock=..., on_selected=...)`; production callers use
the default.

Tests should use the doubles in `cmd_mox/unittests/_stdin_capture_fakes.py`
instead of patching `capture.os`, `capture.select`, `capture.threading`, or the
Windows module seam. `_SystemDouble` delegates any unset operation to the
production system; set only the operation a test needs. The Windows half is
replaced separately with `_WindowsSystemDouble`, whose `windows_flag`,
`handle_override`, and `modules_override` pin the platform branch, the resolved
handle, and the pywin32 module triple. `None` is a meaningful override (no
handle or no modules), which is why the double uses an `_Unset` sentinel for
delegation.

The production operations still live behind factories such as
`_create_stdin_poller`, `_stdin_handle`, and `_windows_modules`, and
`test_stdin_system.py` holds their contract tests. Those factories exist so the
system can be exercised without a Windows host; strategy tests should not reach
for them directly.

Replacing `os` globally used to be the only option, and the pytest 9.2 trap is
still worth knowing if a test has no system seam. A `monkeypatch.setattr` on a
module object is process-wide and stays active until the fixture tears down,
which is _after_ pytest has torn down the test's capture. pytest 9.2 added an
`os.fstat` call to that teardown: `_pytest.capture.FDCapture.snap()` stats its
own temporary file before reading it. A stub that rejects _every_ descriptor
therefore fails pytest's capture rather than the code under test, and the
failure points at the test's `raise` with no CmdMox frame in the traceback.
Prefer a system double; when a global patch is unavoidable, narrow it to the
inputs the test owns and pass everything else through.

[pytest-bdd]: https://github.com/pytest-dev/pytest-bdd
[pytest-bdd-851]: https://github.com/pytest-dev/pytest-bdd/pull/851
[pytest-bdd-901]: https://pypi.org/project/pytest-bdd/9.0.1/

## Linting

CmdMox uses a five-tier linting pipeline. Run it with:

```bash
make lint
```

The `lint` target first builds the development environment through `make build`
and runs the YAML lint gate through `make yamllint` and `make actionlint` (see
[YAML lint](#yaml-lint)). It then runs the five lint tiers; `make skylos` and
`make duplication` run the last two on their own:

1. `ruff check`
2. Pylint on uv-managed PyPy 3.12
3. CPython 3.14 Pylint with `df12_python_lints`, followed by `ambrleaks`
4. a blocking Skylos dead-code scan of the production package
5. the blocking nose code-duplication gate

Ruff is the fast first tier. It enforces import order, pycodestyle and Pyflakes
rules, pathlib usage, docstring rules, pytest rules, selected Ruff preview
rules, and a broad set of code-health checks imported from Episodic.

Pylint is the slower second tier. It runs after Ruff because it catches
different classes of problems, especially logging format mistakes, pattern
matching issues, selected refactoring hints, environment and subprocess
footguns, and module or function shape limits. The Pylint tier is intentionally
focused: `pyproject.toml` disables all Pylint messages by default and then
enables only the selected messages that complement Ruff.

The DF12 tier is isolated from the project environment and uses uv-managed
CPython 3.14. Its separate `pylintrc-df12.toml` enables every DF12 checker
against CmdMox's supported Python 3.12 source baseline. `ambrleaks` then scans
the test snapshot area for unredacted values.

Skylos is the fourth tier. It runs as the installed `df12-skylos` command from
[df12-python-lints](https://github.com/leynos/df12-python-lints), whose
`skylos` extra carries the one Skylos pin. It scans the roots in
`[tool.df12_skylos]` (`cmd_mox`) without treating test references as live
callers (the exclusions live in `[tool.skylos]`), and fails the local gate and
Linux CI when it reports unexplained dead code. The scan uses only local static
analysis: uploads, provenance collection, and grep verification are disabled.
The command's behaviour and tests live in df12-python-lints, and CI runs it
through `make lint`.

The nose duplication gate is the final tier. It runs the installed
`df12-duplication` command, which downloads the `nose-cli` release named by
`[tool.nose] version` and fails when it finds a clone family no reasoned
exception covers. See [Code-duplication gate](#code-duplication-gate) below.

## Docstring coverage

`make lint` depends on `make interrogate`, which requires a docstring on every
module, class and function under `cmd_mox`, `tests`, `scripts`, `examples` and
the root `conftest.py`. The target runs interrogate 1.7.0 through the vendored
`uv` helper with `-vv --fail-under 100`, and also fails on any `MISSED` row,
because interrogate rounds its percentage to one decimal and a single gap among
thousands of definitions would otherwise pass. The module `__getattr__`, an
overloaded function, is ignored by name in `[tool.interrogate]` because
interrogate does not recognize the `typ.overload` alias and Ruff (D418) forbids
a docstring on a stub; since that name also hides the implementation and its
nested definitions, `tests/test_interrogate_gate.py` asserts that the exclusion
names only that function and that the implementation is documented. The same
test holds the pin, the flags, the targets, CI's uv setup and the failing paths
of the target.

`tests/test_interrogate_gate.py` chooses the files the gate must cover through
`_tracked`. In a checkout it asks Git for the tracked files matching the
patterns, so untracked build output and virtual environments are never
inspected. Mutmut's sandbox is a copy inside the checkout, where Git resolves
the outer repository rather than the copy, so a successful lookup that names a
different root selects a walk of the copied tree that skips generated
directories and symlinks and propagates any directory it cannot read. When the
Git query fails, only its line-anchored `fatal: not a git repository`
diagnostic selects that walk; any other failure propagates, so a permission or
configuration error cannot silently pass the gate. Every Git child also runs
with the repository-location variables (`GIT_DIR`, `GIT_WORK_TREE`,
`GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES` and
`GIT_COMMON_DIR`) removed, so a hook environment cannot re-point the lookup
away from the repository `-C` names.

## YAML lint

`make lint` runs `yamllint --strict` over every Git-tracked `*.yml` and
`*.yaml` file, then `actionlint` over the workflows, which also runs
`shellcheck` over their `run:` scripts. Install yamllint 1.38.0, actionlint
1.7.12 and shellcheck 0.11.0 locally, as CI does through the shared
`install-yaml-lint` action, so results agree. Run the targets from the
repository root: yamllint resolves `.yamllint.yml`, which extends the estate
base `.yamllint-estate.yml` (copied verbatim, never edited here), against the
working directory. `.github/actionlint.yaml` declares the `ubicloud-*` runner
labels. `tests/yaml_lint/` judges the Makefile and workflow wiring against
fixtures and then the real files, pins the estate base, and runs the Make
targets with stand-in tools (and the real yamllint when installed) to prove the
tracked-files list, that a tool failure fails its target, and that a failed
file enumeration stops the gate before the linter runs.

## Makefile lint variables

The `Makefile` exposes the lint runner through variables so developers and
Continuous Integration (CI) jobs can override the runtime without editing
project files.

| Variable                  | Default                                                                                                                                        | Purpose                                                                           |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| `RUFF_VERSION`            | `0.17.8`                                                                                                                                       | Pins the Ruff release used by lint and format targets.                            |
| `RUFF`                    | `$(UV_GATE) tool --from ruff@$(RUFF_VERSION) -- ruff`                                                                                          | Runs the pinned Ruff command via the vendored helper's tool channel.              |
| `TY_VERSION`              | `0.0.74`                                                                                                                                       | Pins the `ty` release used by the typecheck target.                               |
| `TY`                      | `$(UV_GATE) tool --from ty@$(TY_VERSION) -- ty`                                                                                                | Runs the pinned `ty`; `--python .venv` points it at the project environment.      |
| `PYLINT_PYTHON`           | `pypy@3.12`                                                                                                                                    | Selects the Python interpreter used by `uv tool run` for Pylint.                  |
| `PYLINT_TARGETS`          | `cmd_mox conftest.py examples tests`                                                                                                           | Lists the directories and files linted by Pylint.                                 |
| `PYLINT_VERSION`          | `4.0.9`                                                                                                                                        | Pins the Pylint release run by the second tier.                                   |
| `PYLINT_BASELINE_DISABLE` | Existing cmd-mox baseline                                                                                                                      | Temporarily disables legacy Pylint findings while keeping the second tier active. |
| `PYLINT`                  | `$(UV_GATE) tool --managed-python --python $(PYLINT_PYTHON) --from 'pylint==$(PYLINT_VERSION)' -- pylint --disable=$(PYLINT_BASELINE_DISABLE)` | Builds the full PyPy Pylint command.                                              |
| `DF12_PYTHON`             | `3.14`                                                                                                                                         | Selects CPython for the isolated DF12 tooling tier.                               |
| `DF12_PYTHON_LINTS_REF`   | `53468d808fb322146f084bc282a83d934c62ebc5`                                                                                                     | Pins the immutable df12-python-lints revision for every DF12 tool.                |
| `DF12_PYTHON_LINTS`       | `git+https://github.com/leynos/df12-python-lints.git@$(DF12_PYTHON_LINTS_REF)`                                                                 | Identifies the common source for the Pylint plugin, `ambrleaks` and both gates.   |
| `DF12_PYLINT`             | uv-isolated Pylint under CPython 3.14                                                                                                          | Runs the enabled DF12 checker set with `pylintrc-df12.toml`.                      |
| `AMBRLEAKS`               | uv-isolated `ambrleaks` under CPython 3.14                                                                                                     | Scans tracked test snapshot files for unredacted values.                          |
| `SKYLOS`                  | uv-isolated `df12-skylos` under CPython 3.14                                                                                                   | Runs the dead-code gate; the package's `skylos` extra carries the one Skylos pin. |
| `DUPLICATION`             | uv-isolated `df12-duplication`                                                                                                                 | Runs the duplication gate; `[tool.nose] version` is the only detector pin.        |

_Table 1: Makefile variables for the lint pipeline._

`tests/test_toolchain_contract.py` enforces that the Makefile's pinned
`RUFF_VERSION` and `TY_VERSION` match the versions used in Continuous
Integration (CI), so the two never drift apart silently.

The nose detector version lives only in `[tool.nose].version` in
`pyproject.toml`; the `df12-duplication` command verifies the downloaded
release against the digest table shipped in the pinned package.

Override variables on the command line when a local investigation needs a
different target set or interpreter:

```bash
make lint PYLINT_TARGETS=cmd_mox/ipc PYLINT_PYTHON=pypy@3.12
```

Do not bypass `make lint` for normal validation. Running the target keeps the
Ruff, PyPy Pylint, DF12 Pylint, snapshot-leak, Skylos, duplication and spelling
gates ordered consistently with CI and preserves the shared `uv` cache
configuration.

## Documentation example gate

`README.md`, `docs/users-guide.md`, and `docs/v0-3-0-migration-guide.md` are
gated: every fenced block in them must sit directly below a marker comment that
says how the suite treats it. The gate lives in
`tests/helpers/documentation_examples.py`; its executed tests are in
`tests/test_documentation_examples.py`, with property tests of the fence parser
in `tests/test_documentation_examples_properties.py` and a behavioural scenario
in `features/documentation.feature`. Design decision
[8.10](python-native-command-mocking-design.md#810-design-decisions-for-api-documentation-completeness)
records the rationale.

| Marker                                | Fence                 | What the suite does                                                                                                                                                                                  |
| ------------------------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `<!-- tested-example: NAME -->`       | `python`              | Runs it in a fresh interpreter. A module-level `test_*` function or `Test*` class runs under pytest; anything else runs as a script. It must contain an `assert` on something other than a constant. |
| `<!-- conftest-example: NAME -->`     | `python`              | Writes it as the `conftest.py` for that document's pytest examples. A document without one inherits the README's; at most one per document.                                                          |
| `<!-- fixture-example: NAME -->`      | `json`                | Loads it with `FixtureFile.from_dict()`.                                                                                                                                                             |
| `<!-- shell-example: NAME -->`        | `shell`               | Publishes it without running it.                                                                                                                                                                     |
| `<!-- illustrative-example: NAME -->` | any declared language | Publishes it without running it, but only when a bullet elsewhere in the document names it and gives a reason.                                                                                       |

_Table 2: Documentation example markers._

Rules contributors meet in practice:

- `NAME` uses lowercase letters, digits, and hyphens, and must be unique across
  all gated documents, including shell and illustrative fences.
- Only blank lines may separate a marker from its fence. An unmarked fence, or
  any fence inside a blockquote, fails the gate.
- Tested examples run with closed standard input, a 120-second timeout, the
  checkout first on `PYTHONPATH`, and no inherited `PYTEST_*`, `CMOX_*`, or
  `CMD_MOX_*` variables. Resolve shimmed commands with `shutil.which` so the
  example also holds on Windows.

Under mutation testing, the contracts that execute an example in a child
interpreter — `test_published_example_behaves_as_documented` and
`test_a_failing_example_fails_the_gate` in
`tests/test_documentation_examples.py`, plus the tested-example scenario in
`tests/test_documentation_bdd.py` — skip while `MUTANT_UNDER_TEST` is set. The
child imports `cmd_mox` through mutmut's trampolines, which read the project
configuration from the child's working directory, and mutation attribution
cannot see work done in a subprocess. The skip is scoped to those contracts so
the parser tests and `test_published_fixture_loads` keep their attribution. The
same pattern is used for `tests/test_atomic_write_process_boundary.py` (see the
mutation section).

Check a documentation change with:

```shell
uv run --group dev pytest tests/test_documentation_examples.py tests/test_documentation_examples_properties.py tests/test_documentation_bdd.py
```

## Package contents

The built distribution must install only the `cmd_mox` package. Design decision
[8.14](python-native-command-mocking-design.md#814-design-decisions-for-distribution-contents)
records the rationale. `pyproject.toml` sets
`[tool.setuptools.packages.find] include = ["cmd_mox", "cmd_mox.*"]` because
pyproject-based setuptools discovery defaults to namespace packages, so without
an `include` every repository directory (`tests`, `scripts`, `examples`,
`docs`) becomes a candidate. The 0.2.0 wheel shipped a top-level `tests`
package for exactly this reason. `cmd_mox/unittests` is part of `cmd_mox`, and
ships deliberately.

`tests/test_packaging_contract.py` applies the configured discovery rules and
fails if any package outside `cmd_mox` would be installed. Before a release,
also inspect the built artefacts:

```shell
uv build --out-dir /tmp/cmd-mox-dist
uvx check-wheel-contents /tmp/cmd-mox-dist/*.whl
uvx twine check --strict /tmp/cmd-mox-dist/*
```

Because the installed distribution no longer exposes the repository's `tests`
package, test code that runs pytest in a fresh process must put the checkout on
the import path itself. The `run_nested_pytester` fixture in the root
`conftest.py` passes `-o pythonpath=<checkout>` for this reason.

## Snapshot testing

The development dependency group includes
[syrupy](https://github.com/syrupy-project/syrupy), which provides the
`snapshot` fixture used by the IPC model and server callback tests, and by the
replay tests. These tests compare serialized payloads and user-visible messages
with the tracked `.ambr` files in `tests/__snapshots__` and
`cmd_mox/unittests/__snapshots__`.

Run the snapshot tests with the normal test command:

```bash
uv run pytest tests/test_ipc_models_unit.py tests/test_ipc_server_callbacks.py \
  cmd_mox/unittests/test_fixture_file.py \
  cmd_mox/unittests/test_replay_session_reporting.py \
  cmd_mox/unittests/test_controller_replay.py
```

The `cmd_mox/unittests` snapshots are:

- `cmd_mox/unittests/__snapshots__/test_fixture_file.ambr` — serialized
  fixture documents at the current and legacy schema versions, compared with the
  `to_dict()` output.
- `cmd_mox/unittests/__snapshots__/test_replay_session_reporting.ambr` — the
  `verify_all_consumed()` message for the zero-argument, multi-argument, and
  three-unconsumed cases.
- `cmd_mox/unittests/__snapshots__/test_controller_replay.ambr` — the
  `UnexpectedCommandError` text for a strict miss.

Messages under snapshot must name field paths and JSON type names only: no
fixture paths, temporary directories, or `repr` of user-supplied values.
`make lint` runs `ambrleaks` over `tests` and `cmd_mox/unittests` to enforce
that.

When an intentional payload change requires new expected output, update the
snapshots explicitly and review the resulting `.ambr` diff:

```bash
uv run pytest cmd_mox/unittests/test_fixture_file.py \
  cmd_mox/unittests/test_replay_session_reporting.py \
  cmd_mox/unittests/test_controller_replay.py \
  --snapshot-update
```

Run the focused tests again without `--snapshot-update` before committing so
that the committed snapshots are verified rather than rewritten.

## Where tests go

Four locations hold tests, and each has a distinct role. `testpaths` in
`pyproject.toml` names `cmd_mox/unittests/`, `tests/`, and `examples/`
directly; the `features/` scenarios are collected through the bound
`tests/test_*_bdd.py` modules rather than as a tree of their own.

| Area                           | Responsibility                                                                                                          | Command     |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------- | ----------- |
| `cmd_mox/unittests/`           | Unit tests for one internal module or helper, shipped inside the package, with shared fakes in the same tree.           | `make test` |
| `tests/`                       | Behavioural and integration tests: whole-controller flows, process-boundary tests, and contracts over repository files. | `make test` |
| `features/` and `tests/steps/` | Gherkin scenarios and their step definitions, bound by `@scenario` in the `tests/test_*_bdd.py` modules.                | `make bdd`  |
| `examples/`                    | Runnable examples of the public API, written from a reader's point of view rather than as unit tests.                   | `make test` |

_Table 3: Test areas, their responsibilities, and the make targets that run
them._

Placement rules:

- A test that exercises one internal function or helper belongs in
  `cmd_mox/unittests/`. Tests there may import private names; tests elsewhere
  should prefer the public surface.
- A test that drives the controller, a shim, or a real child process belongs in
  `tests/`. The tree root carries no `__init__.py`, so Pylint walks it as a
  plain directory and the module ceiling applies to every module in it.
- A user-visible workflow with more than a couple of steps belongs in a
  `features/*.feature` file with its steps in `tests/steps/`, bound by a
  `@scenario` in the matching `tests/test_*_bdd.py` module.
- A snippet a reader would copy belongs in `examples/`, using
  `examples/_utils.resolve_command()` so it also resolves on Windows.
- Shared fakes and fixtures live beside the tree that uses them:
  `cmd_mox/unittests/` holds the Windows, stdin, and named-pipe doubles, and
  `tests/helpers/` holds the documentation, release, and IPC helpers.

Discovery and targets:

- `make test` runs the whole suite through `uv_gate` in the `dev` group, in
  parallel with `pytest-xdist`.
- `make bdd` runs the representative modules listed in `BDD_MODULES`; a version
  bump can break step injection in every module while collection still passes,
  so the gate executes scenarios rather than collecting them.
- Tests that bind Unix domain sockets carry
  `@pytest.mark.requires_unix_sockets`; the marker is skipped automatically
  where Unix sockets are unavailable. Tests in `tests/` should also take the
  `short_unix_socket_path` fixture, which `tests/conftest.py` provides, so the
  path stays under the platform's length limit.
- Tests that need a genuine Windows host are listed in `WINDOWS_SMOKE_ARGS` in
  the `Makefile` and run through `make windows-smoke`. Everywhere else,
  Windows-only code is exercised by injecting a stand-in module or backend, as
  [Named-pipe backend selection](#named-pipe-backend-selection) describes.
- Keep each module under the 800-line ceiling enforced for `tests/`; see
  [the module ceiling paragraph](#pyprojecttoml-lint-configuration) for why
  `cmd_mox/unittests/` is not linted for length.

Documentation examples are not a separate test tree. Fenced blocks in the three
gated documents are checked by the documentation example gate: `tested-example`
fences are executed in a child interpreter and `fixture-example` fences are
loaded, while `shell-example` and `illustrative-example` fences are published
but not run. An example is therefore tested by placing it in one of those
documents with the right marker rather than by copying it into a test module.
The gate covers only those documents, so prose in this guide is not executed.
See the [documentation example gate](#documentation-example-gate) section for
the markers and the limits.

## Property-based testing

The development dependency group includes
[Hypothesis](https://hypothesis.readthedocs.io/) (`hypothesis>=6`), which
generates inputs for property-based tests: rather than asserting a fixed table
of examples, a property states an invariant that must hold across a broad input
space.

`cmd_mox/unittests/test_command_double_matches.py` uses it to exercise
`CommandDouble.matches`, generating command-name pairs to check that a double
never matches an invocation for a different command.

Run the affected test module with the normal test command:

```bash
uv run pytest cmd_mox/unittests/test_command_double_matches.py
```

Hypothesis complements the snapshot tests above rather than replacing them:
snapshots pin exact serialized output, while properties assert relations that
should hold for every generated input.

### Replay matching and consumption

`InvocationMatcher` is a stateless selector: `matches()` is a pure predicate,
and `find_match()` ranks only the `(original_index, recording)` candidates its
caller supplies. `find_match(invocation, candidates)` returns the supplied
original index of the best candidate, or `None` when no candidate is
compatible. This candidate-pair signature intentionally replaces the earlier
`(invocation, recordings, consumed)` shape for direct callers of the exported
matcher; `ReplaySession.match()` remains the supported replay surface. The
constructor's mode flag is `strict_matching`, the same name `ReplaySession`
uses, and the two layers are wired with it. The former `strict` keyword is a
deprecated alias that warns; passing both names raises `TypeError`.
`CommandDouble.replay()` keeps its documented `strict` keyword and maps it to
`strict_matching` at the session boundary. `ReplaySession.match()` owns
consumption. Under its lock it filters out recorded indices already in
`_consumed`, passes the remaining candidates in fixture order, and marks the
returned original index as consumed before building the response. The matcher
therefore never reads or mutates consumption state, and the session keeps
fixture-list indices for response lookup and verification.

The ranking key is `(stdin_match, matching_env_pairs, env_subset_size)`, then
the lower `sequence` value, then the first candidate encountered. Because the
session supplies candidates in fixture order, its exact ties resolve to the
earlier remaining fixture-list position. See the design document's
[matcher description](python-native-command-mocking-design.md#955-invocationmatcher)
and
[decision rationale](python-native-command-mocking-design.md#91013-invocationmatcher-extraction-and-best-fit-scoring).

### Replay properties, oracles, and mutants

The replay layer carries four kinds of generated test, all built on
`cmd_mox/unittests/_replay_helpers.py`:

- **Round-trip property** (`test_fixture_round_trip.py`): generated fixtures the
  writer can emit survive `to_dict()`/`from_dict()` and `save()`/`load()`
  unchanged. Hypothesis samples that space rather than exhausting every
  possible output. A checked-in golden fixture carrying the legacy
  two-component schema version proves the reader still accepts older output and
  normalizes it.
- **Oracle property** (`test_invocation_matcher_properties.py`): an independent
  reimplementation of best-fit selection,
  `_replay_helpers.oracle_find_match()`, must agree with
  `InvocationMatcher.find_match()` for every generated scenario. The oracle is
  deliberately written from the design document rather than from the matcher.
- **State machine** (`test_replay_session_state_machine.py`): a
  `RuleBasedStateMachine` drives matches and verifications and models the
  consumed set itself, so exhaustion, partial verification, and the reported
  indices are predicted rather than observed. The encoding examples that pin
  `save()`/`load()` to UTF-8 live in `test_fixture_encoding.py`.

- **Seeded mutants**: hand-built variants of the selection loop (tie-break by
  list index, ignoring the consumed set, swapping the first two score
  components) run through the same `check_find_match()` on named witnesses.
  Each must be rejected. Mutants are never run against generated inputs:
  Hypothesis keys its example database per test function, so a mutant run would
  pollute the real property, and failing generated runs shrink and threaten the
  per-test timeout. A witness is deterministic and cheap.

Each property has a non-vacuity control. `classify_scenario()` labels how the
winner beat the runner-up (`won on stdin`, `won on env pairs`, and so on), one
witness per label asserts the label and oracle agreement, and one
`hypothesis.find()` per label proves the scenario strategy can reach it.
`classify_fixture()` does the same for the round-trip property's coverage
classes.

Two Hypothesis details matter when editing these tests. A positional
`@given(strategy)` fills the _trailing_ positional parameters, so pass
strategies by keyword when the test also takes a pytest fixture. And a
`hypothesis.find()` call only uses `max_examples=2000` when no `settings`
argument is supplied; passing one inherits the profile's default budget of 100.

## Replay test helpers

`cmd_mox/unittests/_replay_helpers.py` is shared scaffolding, not library code.
It has no `test_` prefix, so pytest does not collect it, and it is excluded
from the Skylos and mutation scans. It exports:

- `RecordedInvocationSpec` and `ReplayScenario` — frozen dataclasses describing
  one recording's overrides and one matching scenario.
- `make_recorded_invocation()`, `make_invocation()`, and
  `write_fixture_file()` — builders with replay-test defaults.
- `recorded_invocations()`, `fixture_metadata()`, `scrubbing_rules()`,
  `fixture_files()`, and `replay_scenarios()` — Hypothesis strategies.
- `oracle_find_match()`, `classify_scenario()`, and `check_find_match()` — the
  independent oracle, its coverage classifier, and the shared assertion helper.
  `check_find_match()` supplies the real matcher the same unconsumed indexed
  candidates that `ReplaySession` does, and it also checks that the matcher
  mutates neither input.

Because the module is not a `test_*.py` file, it does not receive the test
per-file ignores: keep functions within `max-args = 4`, avoid bare `assert`,
and give every helper a docstring.

## Fixture test helpers

`cmd_mox/unittests/_fixture_helpers.py` is shared test scaffolding, not library
code. It has no `test_` prefix, so pytest does not collect it, and it exports:

- `sample_invocation()` — builds a sample `git status` recording with the given
  sequence number.
- `sample_metadata()` — returns fixture metadata created with the default
  factory.
- `sample_fixture()` — builds a fixture from sample metadata and the supplied
  or default recordings.
- `fixture_with_rule()` — returns a sample fixture mapping that includes one
  scrubbing rule.

Its consumers are `cmd_mox/unittests/test_fixture_file.py` and
`cmd_mox/unittests/test_fixture_versioning.py`. The latter is the dedicated
home for schema version parsing and migration tests.

The pytest-plugin lifecycle tests share their own helpers outside
`_fixture_helpers.py`:

- `tests/helpers/pytest_plugin.py` provides the note-probe conftest and module
  generators (`note_probe_conftest()`, `note_probe_module()`, and
  `dynamic_note_probe_module()`) plus `read_note_probe()` for the captured
  exception type, notes, and teardown sections.
- `tests/helpers/controller.py` exports `enter_replay_and_raise()` for the
  controller note tests.
- The root `conftest.py` defines the `make_manager()` fixture, which builds a
  plugin manager backed by a stub `CmdMox`;
  `tests/helpers/pytest_plugin_stubs.py` holds the stubs and
  `ExitSpyCmdMoxManager`.

## Atomic file persistence

Internal JSON and state writers must call
`cmd_mox._atomic_write.atomic_write_json` or `atomic_write_bytes` rather than
`Path.write_text` or `os.replace` directly. The module is private: nothing in
it is exported from `cmd_mox`.

The helper serializes before touching the filesystem, writes a unique
`.<name>.<random>.tmp` sibling, applies the requested mode with `fchmod` before
any content, calls `os.fsync`, renames with `os.replace`, and syncs the parent
directory where the platform supports it. A failure raises `AtomicWriteError`,
an `OSError` subclass carrying `path`, `stage`, and `target_replaced`, and
chains the original cause. Failures before the rename remove the temporary
file; a failure after it never rolls back.

Test conventions introduced with the helper:

- Assert POSIX permissions with `stat.S_IMODE` and skip Windows explicitly.
  The umask fixture sets the process umask for one test and restores it in
  `finally`; `os.umask` is process-wide, so never leave it changed.
- Inject faults through the module-local stage functions
  (`cmd_mox._atomic_write._replace`, `_write_all`, and so on), never by patching
  `os`, `tempfile`, or `pathlib` globally. The fault table in
  `cmd_mox/unittests/test_atomic_write_faults.py` is keyed by
  `AtomicWriteStage`; a new stage without a fault fails the suite.
- Create a `tempfile.TemporaryDirectory()` per example inside a Hypothesis
  test rather than using the function-scoped `tmp_path` fixture, which
  Hypothesis rejects. Declare such properties as module-level functions: a
  bound method is a new executor per instance, which trips Hypothesis's
  `differing_executors` health check under repeated runs.
- Launch child processes with `python -I` and an explicit `sys.path` entry for
  the repository root, so a stray `json.py` in the temporary working directory
  can never shadow a standard-library module.
- `tests/test_atomic_write_process_boundary.py` skips when `mutmut` is
  imported, because the mutation trampoline cannot be imported from a child
  process outside the sandbox root.

## Shim process startup

`cmd_mox.shimgen` writes the entries and `cmd_mox.shim` is the script those
entries run. `cmd_mox.shim_health` is the read-only classifier behind both
paths, and `cmd_mox.shim_publish` performs the Windows launcher write.

### Generation and registration

`create_shims()` is the bulk path. `CmdMox._start_ipc_server()` calls it with
the session's shim directory and the full command set when replay begins, and
it replaces existing entries in that session-private directory. `ensure_shim()`
is the late-registration path: `CmdMox.register_command()` calls it only while
the controller is in `Phase.REPLAY` and the environment has a shim directory,
so a double registered after replay still gets a usable entry without
restarting the IPC server. A failed late registration discards only the name it
added, so the same command can be registered again once the underlying problem
is fixed.

`ensure_shim()` validates the directory and command name, then classifies the
existing entry through `inspect_shim()`. A `ShimHealth.HEALTHY` entry is reused
untouched, a `ShimHealth.REPAIRABLE` one is rewritten, and a
`ShimHealth.FOREIGN` one raises `FileExistsError`. The template is checked for
existence and executability only on the repair path, so a healthy shim costs no
writes. On Windows, health is an exact byte comparison against the launcher the
generator would write now, so that byte sequence is the definition of a healthy
entry.

The write itself has two shapes. On POSIX the entry is a symlink to
`SHIM_PATH`, which is the resolved path of `cmd_mox/shim.py`. On Windows it is a
`name.cmd` batch launcher that runs `SHIM_PATH` with the current interpreter,
and the launcher bytes are rebuilt from the current interpreter on each
inspection and compared byte for byte.

The two entry points apply different replacement policies. `create_shims()` is
the bulk creator: in the session-private directory it replaces an existing
entry without classifying it, so a symlink or a matching launcher is
overwritten in place, and on POSIX an existing regular file still raises
`FileExistsError`. `ensure_shim()` instead reuses a healthy entry and rewrites
only a repairable one, which on POSIX includes a dangling or foreign-targeted
symlink; a foreign entry raises. `create_shim_symlinks()` remains as a
deprecated alias for `create_shims()`.

### Execution

`cmd_mox/shim.py` is the code every shim entry runs, in this order:

1. The module performs its own standard-library imports first, including
   `uuid`, before any bootstrap runs.
2. It puts the package root on `sys.path`, so execution through a symlink in
   the temporary shim directory still imports the installed package.
3. In script mode the `if __name__ == "__main__"` guard loads
   `bootstrap_shim_path` from `_shim_bootstrap.py` without importing the
   package, and calls it before the package imports; an imported shim module
   imports it directly instead. `main()` calls it again, and it is idempotent,
   so the duplicate call does not mutate `sys.path` twice.
4. `bootstrap_shim_path()` removes the package directory and any
   `__editable__` markers from `sys.path` temporarily while it loads and caches
   the standard-library `platform`, then restores the removed entries in a
   `finally` block. Its job is to bind the standard-library `platform` into
   `sys.modules` so the package's own `platform.py` cannot shadow it; it runs
   after the module's top-level standard-library imports, so it does not govern
   those.
5. `_resolve_command_name()` takes `CMOX_SHIM_COMMAND` when it is set, and
   otherwise takes the executable name the shim was invoked under.
6. `_validate_environment()` reads `CMOX_IPC_TIMEOUT`, and `main()` anchors one
   monotonic deadline.
7. `_create_invocation()` captures standard input under that deadline and
   copies the environment into an `Invocation`.
8. `_execute_invocation()` calls `invoke_server()`; a passthrough directive in
   the reply sends the invocation through `_handle_passthrough()` and
   `_run_real_command()`, and `report_passthrough_result()` returns the result.
9. `_write_response()` applies the response environment, then writes `stdout`
   and `stderr`, then raises `SystemExit` with the response's status.
10. `_run_as_script()` re-raises `SystemExit` normally; only when a stdin
    worker outlived its deadline does it flush the streams and call `os._exit()`
    with the same status.

The process-exit boundary is the distinction that matters for new code. A shim
entered in-process keeps the caller's streams and never calls `os._exit()`;
that is why `main()` can be tested directly. See
[IPC deadlines and stdin reads](#ipc-deadlines-and-stdin-reads) for the
deadline contract the shim carries, and
[Shim path filtering](#shim-path-filtering) for the bootstrap query itself.

Coverage is split by role. `cmd_mox/unittests/test_shim_generation.py`,
`test_shim_health.py`, and `test_shim_paths.py` hold generation,
classification, and path layout. `test_shim.py`, `test_shim_execution.py`,
`test_shim_dispatch_deadline.py`, and `test_shim_stdin.py` hold in-process
execution. `tests/test_shim_startup.py` and `tests/test_shim_timeout.py` drive
`shim.main()` in-process, with `test_shim_startup.py` also spawning a shim as a
child process for its stdlib-shadowing case. `tests/test_shim_stdin_timeout.py`
starts the generated launcher as a child process.

## Real-command execution through Cuprum

The passthrough path runs the real command through the pinned Cuprum release
(`cuprum==0.2.0b3`); `cmd_mox._cuprum_execution` owns that launch and
`cmd_mox.command_runner.execute_command` translates its outcome to the shim's
exit-code contract. The rationale, the classification of every other execution
site, and the retained-mechanism justifications are in
[the Cuprum adoption assessment](cuprum-adoption-assessment.md).

Implementation constraints for anyone editing this path:

- **The Cuprum import is deferred to the passthrough branch.** Cuprum's import
  costs hundreds of milliseconds in a fresh interpreter, and the shim is a
  one-shot process, so a module-level import would tax every mocked interaction.
  `cmd_mox/unittests/test_cuprum_execution.py::test_import_is_deferred` pins
  the deferral in a child interpreter.
- **Availability is threaded, not global.** `_cuprum_execution.warm()` returns a
  frozen `ImportOutcome(available, elapsed)`; the shim passes `available`
  through `_run_real_command` and `execute_command` into
  `run_command(cuprum_available=...)`. There is no module-level launch-backend
  state.
- **The Cuprum import is excluded from the IPC budget.** The shim warms Cuprum
  on the passthrough branch and extends its anchored deadline by the import
  duration, so a tight `CMOX_IPC_TIMEOUT` can still report the child's result.
- **A system Python without Cuprum still runs the command.** `_load_cuprum` is
  the module's single import boundary: it imports every symbol a launch needs
  (`ExecutionContext`, `ProcessGroupPolicy`, `Program`, `ProgramCatalogue`,
  `StdinInput`, `sh`, and `EnvMode`) together and returns them, or `None`. When
  it returns `None` — Cuprum missing, a broken native extension, or a _partial_
  install that provides some symbols but not others — `run_command` falls back
  to an equivalent `subprocess.run` launch, preserving the issue's "shim starts
  under a system Python" invariant. Selection and execution both use the one
  result, so a launch cannot re-import Cuprum behind the selected label. Both
  paths apply universal-newline translation to stdout/stderr and the platform
  line separator to stdin; a differential test proves the two paths return an
  equal outcome, and a partial-install test pins the fallback.
- **The response contract lives in `execute_command`.** Cuprum raises builtin
  `FileNotFoundError` and `PermissionError`, and its `TimeoutExpired` subclasses
  `TimeoutError`; the fallback raises `subprocess.TimeoutExpired`, which is
  not a `TimeoutError`. `execute_command` catches both timeout types and maps to
  `127`, `126` and `124`.
- **A timeout discards partial output.** The old `subprocess.run` path
  threw away `exc.output` when the deadline expired, and the new path does the
  same: a `124` response carries only the timeout message. Cuprum keeps the
  partial output on `TimeoutExpired.output` and `.stderr`; forwarding it would
  be an enhancement, not a restoration, so it is left out to keep the
  observable contract unchanged.
- **Session and terminal.** The adapter keeps `ProcessGroupPolicy.INHERIT` on
  every platform, so the child keeps the caller's session and controlling
  terminal. `OWN_GROUP` is not a drop-in alternative: it raises on Windows,
  where POSIX process groups do not exist, and on POSIX it reaches only
  descendants that stay in the owned group. It also starts the child in a new
  session, detaching it from the terminal; do not switch without deciding both
  costs are acceptable.
- **Cancel grace is zero.** Cuprum otherwise waits up to half a second after
  `SIGTERM` before `SIGKILL`, so a child that ignores `SIGTERM` would outlive
  the deadline `subprocess.run` enforced, and that time is charged to the
  shim's shared IPC budget. `_execution_context` sets `cancel_grace=0.0` to
  terminate at the deadline, as before.

`tests/test_cuprum_passthrough.py` drives real Cuprum commands and pipelines
against CmdMox shims, covering the opposite direction from the adapter, and a
real slow-failing-import test proves the deadline extension.

### Passthrough observability

The adapter records two bounded events through
`cmd_mox.ipc._observability.record()`, which updates the in-process counter and
any active `capture_events()` buffer but never logs:

- `ipc.passthrough.import`, with outcome `available` or `unavailable`. On
  failure it also carries a closed-set `error_category` (`module_not_found`,
  `import_error`, `os_error`, or `other`) and the import duration in
  `duration_ms`. The exception message is never recorded, so a broken install
  cannot leak a path or credential.
- `ipc.passthrough.launch`, with outcome `cuprum` or `fallback` naming the path
  taken, and the launch duration in `duration_ms`. It is recorded in a
  `finally`, so a launch that raises is still reported.

Neither event names the command, its arguments, its environment, or any output.
Because `record()` does not log, these events are visible only to in-process
consumers: a test that uses `capture_events()`, or the `counter_snapshot()`. A
shim runs in the launched command's process, so logging them would risk a
configured handler routing a record to stderr and corrupting the command's
output; the events are deliberately process-local and are not sent over IPC to
the controller.

## Shim path filtering

`cmd_mox._shim_bootstrap._should_remove_path_entry` is the boolean query behind
`bootstrap_shim_path()`. A `True` result means remove the entry, and `False`
means keep it.

The query removes an entry when it starts with the `__editable__` marker
prefix, or when the entry resolves to the package directory. It keeps an entry
that matches neither rule. It also keeps an entry whose resolution fails, so
bootstrap does not abort:

- a relative entry whose working directory was deleted raises `OSError`;
- a symlink loop raises `RuntimeError` on Python 3.12 and is tolerated from
  Python 3.13 onwards; and
- an entry the operating system cannot represent, such as one containing an
  embedded null byte, raises `ValueError`.

`bootstrap_shim_path()` calls the query for each `sys.path` entry, clears
`sys.path_importer_cache`, and loads the stdlib `platform` module. If that load
fails, it restores the removed entries. `_BOOTSTRAP_DONE` makes the function
idempotent, so later calls return without changing `sys.path`.

Resolution failure therefore retains the entry rather than raising, so the
unresolvable entry stays on `sys.path`. The covering tests in
`cmd_mox/unittests/test_shim_bootstrap.py` exercise the package match, the
deleted working directory, an injected `ELOOP`, a symlink cycle, an embedded
null byte, and the bootstrap-level retention test.

## Shim generation and late registration

`cmd_mox.shimgen` owns the platform policy for shim paths.
`ensure_shim( directory, name)` is the entry point `CmdMox.register_command`
uses when a command is registered during replay:

- `inspect_shim(directory, name, expected_launcher=..., template=...)` is the
  read-only query behind the command. It returns `ShimHealth.HEALTHY`,
  `ShimHealth.REPAIRABLE`, or `ShimHealth.FOREIGN`, and never writes, unlinks,
  symlinks, or chmods. Both platform oracles are injected, so tests exercise it
  without reading `sys.executable` or the module-level `SHIM_PATH`.
- On POSIX a link is healthy when it resolves to the template. Dangling,
  looping, and foreign-targeted links are repairable.
- On Windows a regular launcher is healthy only when its bytes equal the
  generator's output. Symlinks, directories, and byte mismatches are foreign.
  An unreadable launcher raises `ShimInspectionError`, keeping environmental
  read failures distinct from collisions.
- `ensure_shim` reuses a healthy entry, rewrites a repairable one, and raises
  `FileExistsError` for a foreign entry. The template `chmod` runs only on the
  repair path, so a healthy shim costs no writes.
- Windows late registration publishes atomically: the launcher bytes go to a
  private temporary file that is hard-linked into place. A concurrent entry
  makes the link fail, so no partial launcher is visible at the final path and
  no pathname cleanup can remove another writer's file. When the volume does
  not support hard links (FAT, exFAT), publication falls back to `Path.rename`,
  which on Windows also refuses an existing destination, so the collision
  behaviour is unchanged.
- `create_shims` is the bulk creator used when replay starts. It deliberately
  replaces existing entries in the session-private shim directory instead of
  applying the collision policy; on POSIX a non-symlink entry still raises.

`validate_command_uniqueness` is public because `CmdMox` calls it to reject
case-variant duplicate names. Case folding is Windows-only: macOS
case-insensitive volumes are not detected, and the user guide states that limit.

Regression coverage combines example tests for each classification with
Hypothesis properties for exact-byte launcher health, `ensure_shim` idempotence
over generated names, and the registration rollback invariant. A dedicated
read-only test patches `Path.write_bytes`, `write_text`, `unlink`, `symlink_to`,
`chmod`, `rename`, `replace`, and `os.chmod`, then asserts `inspect_shim`
still classifies entries without invoking any of them. It proves the query
performs no writes through those intercepted operations; it does not intercept
every possible filesystem mutation.

## Platform classification internals

Support classification lives in `cmd_mox/platform.py`. The public helpers
`unsupported_reason()`, `is_supported()` and `skip_if_unsupported()` all call
`_classify_platform()`, which calls `_warn_deprecated_inputs()` and then
`_unsupported_reason_for()`. `_unsupported_reason_for()` returns the reason of
the first `(prefix, reason)` entry in `_UNSUPPORTED_PLATFORMS` whose prefix
matches the effective platform name. The table is empty, so every recognized
host is currently reported as supported. `is_supported()` is the boolean view
of the same reason, so the two public classifiers cannot disagree.

### Deprecation warning attribution

Each public entry point emits one `DeprecationWarning` per deprecated input
supplied to a call. An explicit `platform` argument warns whenever it is not
`None`, including an empty string. A non-empty `CMD_MOX_PLATFORM_OVERRIDE`
warns only when the helper consults it; a truthy explicit `platform` masks the
override for that call. The warnings use `stacklevel=4` so they attribute to
the caller of the public helper. When the `cmd_mox` fixture is the caller, the
warning points at `cmd_mox/pytest_plugin.py` rather than at user code.

### Testing unsupported hosts

Patch `cmd_mox.platform._UNSUPPORTED_PLATFORMS` with a `(prefix, reason)` entry
to exercise the skip path without a genuinely unsupported host:

```python
from cmd_mox import platform

monkeypatch.setattr(
    platform,
    "_UNSUPPORTED_PLATFORMS",
    (("win", "blocked on Windows"),),
)
```

Do not set `CMD_MOX_PLATFORM_OVERRIDE` in new tests; it is deprecated and only
changes classification. To inspect Windows launchers on another host, patch
`cmd_mox._path_utils.IS_WINDOWS` as described in
[design decision 8.13](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override).

The BDD step `the platform override is "{platform}"` remains only so existing
feature files keep parsing. It deliberately changes nothing. Scenarios that
need the Windows branch patch `cmd_mox._path_utils.IS_WINDOWS` instead. See
[Behavioural test gate and pytest-bdd compatibility](#behavioural-test-gate-and-pytest-bdd-compatibility).

## IPC architecture map

The IPC package is a strict layering. `cmd_mox.domain` owns the
transport-independent values (`Invocation`, `Response`, `PassthroughRequest`,
and `PassthroughResult`), and `cmd_mox.ipc.wire` converts between those values
and JSON-ready payloads. Model conversion belongs to the wire codec: everything
above it speaks domain values, and the wire layer is the only place that builds
or validates a model payload dictionary.

Envelope handling is the exception. The client adds the `kind` and
`correlation_id` fields around the wire payload, and the shared server core
reads `kind` to select a handler and strips both envelope fields before the
wire decoder sees the body. That envelope code lives in the client and in
`_server_core`, not in `wire.py`.

The client and the two server transports sit side by side over a shared core.
`cmd_mox.ipc.client` sends a request and decodes the reply.
`cmd_mox.ipc.server` and `cmd_mox.ipc.named_pipe` are sibling transports over
`cmd_mox.ipc._server_core`, which owns the lifecycle scaffolding, the request
pipeline, and dispatch. `cmd_mox.ipc._unix_server_base` resolves the platform's
Unix server class lazily. `cmd_mox.ipc.windows` holds the package's single
`pywin32` import guard, the pipe framing helpers, and the `NamedPipeBackend`
port. The Win32 adapter injects itself into the named-pipe state; the client
does not use that port, and binds the `windows` helpers directly.

For screen readers: The diagram reads top to bottom as importer above imported.
The wire codec imports the domain values. The client and the shared server core
import the wire codec, and the core also imports the domain values. The Unix
and named-pipe transports import the core and inherit their base server from
it. The Unix transport imports the Unix base resolver. The client, the
named-pipe transport, and the Win32 adapter import the Windows module. The
named-pipe transport constructs and injects the Win32 adapter through
`NamedPipeServer._create_backend`.

```mermaid
flowchart TD
    accTitle: CmdMox IPC module layering
    accDescr {
      Import edges point from importer to imported. The wire codec imports
      the domain values. The client and the shared server core import the
      wire codec, and the core also imports the domain values. The Unix and
      named-pipe transports import the core and inherit their base server
      from it. The Unix transport imports the Unix base resolver. The
      client, the named-pipe transport, and the Win32 adapter import the
      Windows module. The named-pipe transport constructs and injects the
      Win32 adapter through _create_backend.
    }
    DOM["cmd_mox.domain<br/>Invocation, Response,<br/>PassthroughRequest, PassthroughResult"]
    WIRE["cmd_mox.ipc.wire<br/>JSON encode and strict decode"]
    CLIENT["cmd_mox.ipc.client<br/>invoke_server,<br/>report_passthrough_result"]
    SERVER["cmd_mox.ipc.server<br/>IPCServer, CallbackIPCServer"]
    PIPE["cmd_mox.ipc.named_pipe<br/>NamedPipeServer,<br/>CallbackNamedPipeServer"]
    CORE["cmd_mox.ipc._server_core<br/>_BaseIPCServer, _CallbackServerBase,<br/>request pipeline"]
    UNIXBASE["cmd_mox.ipc._unix_server_base<br/>resolve_unix_server_base"]
    WIN["cmd_mox.ipc.windows<br/>pywin32 guard, pipe helpers,<br/>NamedPipeBackend"]
    BACKEND["cmd_mox.ipc._win32_named_pipe_backend<br/>Win32NamedPipeBackend"]

    WIRE -- imports --> DOM
    CLIENT -- imports --> WIRE
    CORE -- imports --> WIRE
    CORE -- imports --> DOM
    SERVER -- "imports; inherits its base server" --> CORE
    PIPE -- "imports; inherits its base server" --> CORE
    SERVER -- imports --> UNIXBASE
    CLIENT -- imports --> WIN
    PIPE -- imports --> WIN
    BACKEND -- imports --> WIN
    PIPE -. "constructs and injects" .-> BACKEND
```

_Figure: Domain, wire, client, and the two transports over the shared server
core, with the Unix base resolver and the Windows backend port._

The public package surface is a separate concern from the layering.
`cmd_mox.ipc.__init__` re-exports the domain values for compatibility and the
supported client and server names; `tests/test_ipc_public_api.py` pins that
`__all__` snapshot. The private modules are the extension seams described below.

The runtime path through this stack is the same on both transports:

1. The generated shim's `main()` calls `bootstrap_shim_path()`.
2. `_resolve_command_name()` determines which command the shim represents.
3. `_validate_environment()` reads `CMOX_IPC_TIMEOUT`, and `main()` anchors one
   monotonic deadline from it.
4. `_create_invocation()` captures standard input within that deadline and
   copies the environment.
5. `invoke_server()` encodes the invocation and sends it over the host's
   transport.
6. The server's `_request_pipeline()` parses, validates, and dispatches to
   `handle_invocation`, and the controller's response travels back.
7. A response carrying a passthrough directive sends the shim to the real
   command; `report_passthrough_result()` returns the result to the server.
8. `_write_response()` applies any response environment, writes the standard
   streams, and exits with the response's status.

Transport handling and dispatch stay apart: the transports own framing and
connection limits, and the shared core owns parsing, validation, dispatch, and
observability. Do not move payload dictionaries, `pywin32` constants, or socket
operations across that boundary.

Each transport has distinct deadline behaviour. On Unix the remaining budget is
applied before each blocking socket operation. On Windows the client reuses the
deadline the caller supplied; it computes one after encoding only when no
deadline was supplied. The shim supplies its deadline from before stdin
capture, so a Windows request, report, and passthrough share that original
budget. The shared arithmetic lives in `cmd_mox/ipc/deadline.py`. For the rest
of the contract, see:

- [IPC deadlines and stdin reads](#ipc-deadlines-and-stdin-reads) for the
  shared budget and the stdin capture strategies;
- [IPC request dispatch](#ipc-request-dispatch) for the pipeline itself;
- [Callback server construction](#callback-server-construction) for the shared
  callback signature;
- [Unix server-base selection](#unix-server-base-selection) for the lazy
  resolver; and
- [Named-pipe backend selection](#named-pipe-backend-selection) for the
  injected Win32 port.

## IPC request dispatch

The shared IPC request pipeline keeps transport handling separate from request
dispatch:

- `_REQUEST_HANDLERS` maps each wire `kind` to its validator and the public
  handler-method name.
- `_request_pipeline` parses and validates a request before dispatching it.
- `_execute_request` resolves and calls `handle_invocation` or
  `handle_passthrough_result` on the actual server instance.
- This virtual dispatch is intentional. Do not replace it with fixed
  module-level processors that bypass subclass overrides.
- Direct `_request_pipeline` tests cover parsing, validation, and response
  encoding.
- Socket-level tests cover transport-to-hook dispatch.
- Each request emits exactly one bounded dispatch record with `operation`,
  `kind`, `outcome`, `duration_ms`, an `invocation_id` only for passthrough
  results, and an `error_category` only on failure. Payloads, arguments,
  standard streams, environments, socket paths, and exception messages must
  never be logged.
- Outcomes are `success`, `invalid_request` for validation failures,
  `rejection_frame` for parse failures, and `handler_error`. Parse failures
  return a bounded error response and use `RequestParseError` as their error
  category; validation failures keep the `invalid_request` outcome and use
  `ValidationError`. An empty read is treated as a closed connection, so
  readiness probes emit neither a dispatch record nor a response frame.
- Handler failures are not wrapped. `_execute_request` sees the original
  exception for both request kinds, so `handler_error` records the real
  exception class as their `error_category` (for example `ValueError`). The
  failure response carries the exception message as `stderr`, or the class name
  when the message is empty, with exit code 1. A passthrough result with no
  configured handler still raises
  `RuntimeError("Unhandled passthrough result for {id}")`, so its category is
  `RuntimeError`.
- Both transports report a connection through one shared,
  transport-neutral vocabulary. `cmd_mox/ipc/_connection_events.py` emits an
  `ipc.server.connection` event with one of five outcomes: `receive_timeout`,
  `receive_closed`, `response_dropped`, `read_size_rejected`, or `rejected`. Its
  `error_category` is one of `timeout` (the connection budget expired),
  `peer_closed` (the peer disconnected), `transport_error` (any other transport
  failure), `MessageTooLargeError`, `ClientLimitReached`, `ThreadStartFailed`,
  or `ServerStopping`. The Unix transport and the named-pipe transport map
  their own failures onto this one set, so a timeout on either platform is the
  same `(outcome, error_category)` pair. `read_size_rejected` reports a request
  over the 8 MiB budget, refused before dispatch and answered with no response
  frame; `rejected` reports a 65th concurrent client (`ClientLimitReached`), a
  worker that could not start (`ThreadStartFailed`), or a client admitted after
  shutdown began (`ServerStopping`). Exception messages are never included. The
  event carries a nonnegative `duration_ms` only for a connection that had
  started being served; the admission refusals have no start time, so
  `duration_ms` is absent from the event and its log record. `correlation_id`
  is included only when a validated request identifier is available, and
  `message_size` only for a size rejection, which is logged but never keyed.
  Connection counters vary only along the fixed `operation`, `transport`, and
  `outcome` dimensions plus an approved `error_category`, and the connection
  categories are retained in the counter key, so a Unix timeout and a Unix peer
  close keep separate counters rather than collapsing into one. Correlation
  identifiers and payload data never increase the number of counter keys.

The private deadline helpers accept an optional monotonic clock callable and use
`time.monotonic` when runtime callers omit it. The Unix request handler binds
its clock once and reuses it for each receive-budget check. Tests can pass a
fake clock directly without replacing the process-wide time function.

## Expectation count validation and verification

Count validation lives at the fluent boundary. `Expectation.times_called()`
calls `_validators.validate_expectation_count()`, and `times()` delegates to
`times_called()`, so both aliases and the `CommandDouble` wrappers share one
check. `validate_expectation_count()` delegates to `_validate_int_minimum()`
with `name="count"` and `minimum=0`; the shared helper rejects `bool` before
`int` because `bool` subclasses `int`, then applies the inclusive lower bound.
`validate_retry_attempts()` uses the same helper with a minimum of one. The
float validators share `_validate_finite_minimum()`, which delegates to
`_validate_numeric()`; keep new numeric knobs on those helpers rather than
duplicating the bool and finiteness checks.

`Expectation.times_called()` sets `count_explicit` when it accepts a count. The
flag is excluded from equality and repr because the default value is an
implementation detail. `CmdMox._run_verifiers()` builds the count map from
every mock plus only those spies whose `count_explicit` is true. Mocks always
enforce their count; unconfigured spies stay permissive, reporting their totals
through `spy.call_count` and the assertion helpers rather than failing
verification; stubs are intentionally non-strict and never join the count check.

Ordering is a separate check. `OrderVerifier` does not consult
`count_explicit`; it expands each ordered expectation to its `count` (one by
default) and compares that sequence against the journal. An uncounted
`in_order()` spy is therefore still held to one call in sequence, and an
ordered stub is held to its count even though stubs do not record invocations
on the double. The
[design document](python-native-command-mocking-design.md#24-the-fluent-api-for-defining-expectations)
records the full verification contract.

`Expectation.ordered` is the only ordering state. `CmdMox` no longer keeps an
`_ordered` list; `_run_verifiers()` supplies every registered expectation in
double creation order from `_doubles.values()`. `OrderVerifier` receives that
sequence plus the bounded journal's discarded stub commands. It filters on
`Expectation.ordered` before expanding counts, raises
`ExpectationConfigurationError` when an ordered expectation's stub history was
discarded, and preserves the supplied order for the remaining checks.

`CommandDouble.record_invocation(invocation)` owns the per-double
`is_recording` rule. The regular, rejected, matched-replay, and passthrough
dispatch paths in `cmd_mox/_controller_dispatch.py` all call it; stubs never
append to `double.invocations`. `CommandDouble.in_order()` keeps the private
`controller._register_order()` guard so the flag change is atomic with
recording and a bounded journal raises immediately after discarded stub
history. Direct `Expectation.in_order()` sets the same flag but defers that
check to verification. The
[design document](python-native-command-mocking-design.md#24-the-fluent-api-for-defining-expectations)
records the full contract.

Verification runs before the IPC server stops, so a passthrough spy call can
still be in flight, or can have expired, when counts are checked. The
coordinator registers the invocation at `prepare_request()` time and keeps it
in an unrecorded-invocation registry until the controller appends it to the
completed-call log. `_run_verifiers()` snapshots that registry before the log
and merges both through `verifiers.build_count_map()`, de-duplicating by
invocation ID. A call therefore counts exactly once even if it completes during
verification, and an explicitly counted spy sees a call that started but has
not completed because the call has already happened from the caller's
perspective. Do not move the count check after server shutdown without
preserving that guarantee.

## IPC deadlines and stdin reads

The shim anchors one monotonic deadline in `main()` on both platforms, before
stdin capture, and carries it through context creation, socket connection
retries, request sending, response reads, and passthrough reporting; there is
no longer a Windows branch that leaves the client unbounded. Capture receives
that deadline and spends the remainder with `remaining`, so a slow start-up
shortens the time the stream is given instead of granting it a second full
budget; see the strategies below. The client stores the deadline in
`_ConnectionContext`. On Unix it applies only the remaining time before each
blocking socket operation. On Windows `_send_pipe_request` computes one
deadline after encoding when the context has none and passes it to the connect,
write, and read, so the three cannot each renew the full budget.
`_connect_pipe_with_retries` and `_wait_for_pipe_availability` re-read the
remainder before every attempt and before the fallback sleep.

The shared deadline arithmetic lives in `cmd_mox/ipc/deadline.py`:
`compute_deadline`, `remaining`, `remaining_or_none`, `remaining_ms`,
`timeout_ms` and `wait_with_budget`. `remaining` raises once the budget is
spent, a remainder of exactly `0.0` counts as expired, and callers that treat
an absent deadline as unbounded test `is None` rather than truthiness.
`remaining_ms` rounds a positive remainder up to whole milliseconds and yields
`0` only once it is spent: truncating would let a 1.5 ms remainder wait 1 ms
and report expiry with time left, and a Win32 wait of `0` would check once
instead of waiting. `remaining_ms` and `timeout_ms` cap their result at the
largest finite Win32 wait (`0xFFFF_FFFE`; `0xFFFF_FFFF` is `INFINITE`), because
the validators only require a timeout to be finite: a value such as `1e308`
would otherwise multiply to infinity and raise `OverflowError` out of the wait
instead of bounding it. A wait that reports `WAIT_TIMEOUT` has not necessarily
spent the deadline, so `wait_with_budget` re-checks the absolute deadline after
every timeout and re-waits on the same pending operation while budget remains.
It also accepts a completion only while budget remains, so an operation that
finishes just past the deadline is reported as expired and cancelled rather
than handed on. The named-pipe read and reply waits both go through it. The
named-pipe client-join budget is a separate contract in
`cmd_mox/ipc/_named_pipe_limits.py`: `join_threads_before` joins the given
threads until a deadline and takes a keyword-only `clock`, which it forwards to
`remaining_or_none`. `_NamedPipeState.join_clients` in
`cmd_mox/ipc/named_pipe.py` reads the state's injected clock (`self._clock`) to
compute the deadline and passes the same clock to `join_threads_before`.

Connection retries live in `cmd_mox/ipc/_retry.py`, not in either transport.
`RetryConfig` is frozen and carries `attempts` (total attempts, default 3),
`backoff` (default 0.05 s, the base of the linear delay
`backoff * (attempt + 1)`) and `jitter` (default 0.2, scaling each delay by a
uniform factor in `[1 - jitter, 1 + jitter]`). There is no `retries` keyword or
property; use `attempts`. Construction validates the fields once; there is no
`validate()` method, and the client validates only the timeout, once per
request. The retry helpers are private: `_calculate_retry_delay` floors every
delay at `_MIN_RETRY_SLEEP` (1 ms), so a zero or tiny backoff still yields a
real wait; `_RetryStrategy` supplies the per-attempt failure hook, the
predicate that can narrow which failures are retried, and the sleep callable
that tests replace; `_retry_with_backoff` runs the attempt callable until it
returns. Once the attempt limit is reached, the final failure re-raises at once
rather than sleeping once more, and it is the operation's own exception rather
than a wrapper, so callers can still catch the specific error. The client binds
`cmd_mox.ipc.client.random.uniform` into those helpers, so tests replace that
module attribute rather than the process-wide `random` module. The Unix socket
client and the named-pipe client both call this helper rather than
re-implementing the retry loop.

On the server side, one per-connection deadline is anchored when the connection
begins and shared by the request read and the reply delivery, so a slow reader
cannot renew its budget mid-exchange. The Unix handler updates the socket
timeout from that deadline before each receive and re-draws it immediately
before the reply write and again before the flush; a spent reply budget takes
the `response_dropped`/`timeout` path with the correlation identifier rather
than attempting a second error reply. The named-pipe worker anchors the same
kind of deadline from `outer.timeout` when it starts serving, so its request
read and reply delivery draw on one budget; there is no separate fixed read
limit. `accept_timeout` is the accept loop's poll interval rather than part of
the connection budget. Neither transport imposes an end-to-end deadline over
the whole exchange: the read and the one reply delivery are each bounded by
what remains of the per-connection budget, and a handler that spends the budget
still runs to completion before the reply is withheld.

On the named-pipe server, one per-connection deadline from `outer.timeout`
bounds both the request read and reply delivery, so a slow reader cannot renew
its budget mid-exchange. The shutdown event is the other way out of the wait:
`_stop_backend` joins the clients with `join_clients(self.timeout)`, and each
worker cancels and drains its pending write before it releases the slot. The
drain polls briefly then blocks until the kernel settles the write (the buffer
must outlive the operation), so the join is bounded by `self.timeout` for a
cooperative cancellation but the drain's blocking wait can extend it when a
driver refuses to cancel.

Named-pipe reply delivery lives in `cmd_mox/ipc/_named_pipe_reply.py`, separate
from the connection handler: `_NamedPipeState._deliver_reply` builds a
`ReplyDelivery` per reply and delegates to its `deliver()` method.
`ReplyDelivery` replaces `FlushFileBuffers`. On a server-side pipe handle that
call does wait until the client has read the buffered data, but it takes no
timeout and cannot be cancelled, so a client that never reads blocks the
handler and server shutdown indefinitely. Delivery instead writes the reply
with one overlapped `WriteFile` and then issues a bounded overlapped probe
read, treating the client's close (`ERROR_BROKEN_PIPE` or `ERROR_NO_DATA`) as
the acknowledgement. A close acknowledges the exchange rather than consumption:
a reply that fits the pipe buffer is completed by `WriteFile` before the client
reads it, so a client that closes without reading is still reported as
delivered. That is the guarantee a successful Unix flush gives too, and it is
the strongest one the protocol carries. Data instead of a close leaves the
reply unconfirmed and is reported as a `response_dropped`/`transport_error`
connection event, matching the Unix path. A timeout or shutdown cancels and
drains the pending operation before the buffer, overlapped structure and event
are released: a budget expiry is a `response_dropped`/`timeout` connection
event, while a stop is reported only on the worker's own lifecycle as a
`ServerStopped` completion. A failure of the wait itself drains the operation
too, so no pending I/O outlives the buffer it was given. A reply is written as
a single message even past `PIPE_CHUNK_SIZE`, because a client stops reading at
the first status that is not `ERROR_MORE_DATA`.

The named-pipe worker's own events are a smaller vocabulary than the connection
one. A worker emits `admitted`, `rejected`, `read_size_rejected`, or exactly
one terminal `completed`; a timeout, a peer close, and a dropped reply are
reported through the shared `ipc.server.connection` vocabulary instead, so they
are directly comparable with the Unix transport. The worker event thus
describes a worker's resource lifetime (it was admitted, refused, or completed)
and never a connection's fate.

`accept_timeout` is the accept loop's poll interval on both transports.
`_BaseIPCServer` validates it with `validate_accept_timeout()`, which delegates
the positive-finite check and rejects any value above `MAX_ACCEPT_TIMEOUT`
(`0x7FFF_FFFF` ms, about 24.8 days): that is the longest wait a Unix selector
can represent, and the limit is enforced for both transports rather than
leaving a value only the clamping Windows accept wait could take. Unix passes
the interval to `serve_forever`, and the Windows connect wait is sliced at it
and re-waits on the same pending `ConnectNamedPipe`. It never limits how long a
client may take to connect. On Unix the interval also bounds how long an idle
`stop()` takes to be noticed; on Windows `stop()` signals the accept wait's
stop event, which wakes it immediately, so the interval does not delay shutdown
there.

Stdin capture is bounded by `CMOX_IPC_TIMEOUT` on every platform and for every
stream kind, and all of that logic lives in `cmd_mox._stdin_capture`. Limiting
the component to one deadline and one error type keeps strategy selection,
decoding, and reader-resource ownership out of `cmd_mox.shim`, which only turns
a failure into a diagnostic. The strategies are:

- a zero-timeout readiness probe on a POSIX descriptor, using `select.poll`
  first and `select.select` second, so an unpollable descriptor is detected
  before any bytes are read;
- chunked reads against the remaining budget for pollable descriptors, taken
  through a buffered stream's `read1` when it has one and a descriptor read
  when it does not, and a descriptor read on a daemon worker for regular files,
  which cannot be waited on;
- bounded `ReadFile` chunks on a daemon worker for a resolved Windows handle,
  with `CancelSynchronousIo` followed by a bounded join when the deadline
  expires;
- the stream's own `read()` on a tracked daemon worker when there is no usable
  descriptor or handle.

Every operating-system and process operation those strategies need is reached
through `cmd_mox._stdin_system.SYSTEM_STDIN`, the default `system` argument of
`read_stdin`. A strategy test injects a `_SystemDouble` there rather than
replacing `os`, `select`, or `threading` for the whole process, which keeps
each test's patch local and avoids the global-patch teardown trap described
above.

The Windows arms of that list are covered on POSIX, for the same reason the
named-pipe adapter is: code that only runs on Windows would otherwise sit
uncovered and drag the line-coverage ratchet down, and no Windows runner is
needed to reach it. `test_stdin_capture_windows.py` injects a system whose
`_WindowsSystemDouble` sets `windows_flag=True`, returns a synthetic handle,
and supplies stand-in `win32file`, `win32api`, and `pywintypes` modules. Its
`_Win32Harness` records `ReadFile`, `OpenThread`, `CancelSynchronousIo`, and
`CloseHandle` calls, so the cancellation path — including
`request_synchronous_io_cancel` and `HandleCloser` in `_bounded_thread` — is
driven without a Windows host. Keep new Windows behaviour behind the
`WindowsStdinSystem` half rather than importing `pywin32` at module scope,
where the double could not replace it. The production `_windows_modules`
factory still imports the modules lazily, and `test_stdin_system.py` pins its
import order and its behaviour when pywin32 is absent.

A stream that never reaches EOF leaves its reader blocked inside the stream.
That thread cannot be joined because only the stream's owner can end the read,
so a finished worker is pruned from the registry and a live one stays in it.
`os._exit()` must therefore stay out of `main()`: an in-process caller that can
reach `main()` shares the process with other tests and code, and terminating it
would be a hostile side effect. Instead, `main()` raises `SystemExit`, and the
script entry point `_run_as_script()` inspects `outstanding_workers()` and calls
`os._exit()` with the same status only when it finds one. Normal exits re-raise
`SystemExit` and keep the ordinary interpreter shutdown, which flushes streams
and runs `atexit` handlers. The wrapper maps a non-integer status, such as the
message string `sys.exit("fatal")` carries, to `1` rather than reporting it as
success.

`tests/test_shim_stdin_timeout.py` starts the generated launcher as a child
process with an open stdin writer, so it is the only test that observes the
process-lifetime half of this contract. It is listed in `WINDOWS_SMOKE_ARGS`,
because the Windows `.cmd` launcher path, the native handle strategy, and the
launcher's exit-status forwarding can only be exercised there; the Unix
capability marker is deliberately not applied, so the cross-platform cases run
on both hosts.

A green Windows run of that process test does not by itself prove that native
cancellation worked. The shim can reach status `1` either because
`CancelSynchronousIo` released the blocked `ReadFile` within the grace, or
because the reader stayed alive and the script entry point used its tracked
worker `os._exit()` fallback; both are valid shutdowns. The native path is
covered separately: `test_windows_cancel_lets_the_worker_exit_within_the_grace`
in `test_stdin_capture_windows.py` has the stand-in `CancelSynchronousIo`
release the read and asserts that `StdinTimeoutError.worker_alive` is false,
which can only happen when the worker exited during the grace without a forced
process exit. The grace itself (currently one second) is additional to the
capture deadline, so the deadline bounds how long input is awaited, while the
diagnostic and exit follow the cancelled read's cleanup.

The launcher needs no explicit `exit /b %ERRORLEVEL%`. `setlocal` ends
implicitly when the batch file ends, and `endlocal` does not touch
`ERRORLEVEL`, so the status the Python shim exits with is the status `cmd.exe`
reports. The assertion on a forwarded exit code of `3` in
`tests/test_shim_stdin_timeout.py` is what holds that behaviour in place: if a
future launcher change ever scrubs the status, that test fails on Windows.

The shim emits bounded IPC observability events when stdin capture completes,
times out, or fails, and when writing or flushing a response stream fails. The
stdin boundary is a separate event type. `ipc.shim.stdin_read` is a
`StdinCaptureEvent`, not an `IPCEvent`, because it records dimensions no IPC
emitter produces: the closed-set capture strategy (`poll`, `regular`, `win32`,
or `fallback`), whether a reader worker was still alive when the capture ended,
and how many abandoned workers remained registered. `IPCEvent` carries the
operation, outcome, error-category, elapsed duration, and correlation
identifier that the IPC and response-stream events share, and no longer carries
the stdin-only fields. The strategy is reported at selection time, so a
timed-out or failed capture still says which strategy was bounding it. Only the
strategy joins the counter key; worker state stays in the structured record
because its cardinality is not bounded. These events do not include exception
messages or stream contents. If the deadline expires after stdin capture but
before initial dispatch, the shim emits one `ipc.shim.ipc_request` event with
outcome `deadline_expired` and does not dispatch the invocation. Its elapsed
duration measures the dispatch budget check. If the original deadline expires
while the real command runs, the shim emits an `ipc.shim.passthrough_report`
event with outcome `deadline_expired` and does not dispatch a report. Its
elapsed duration includes the real command's runtime. Failures after either
dispatch are covered by `ipc.client.request` events, without a duplicate shim
event. Server connection outcomes, on both transports, use
`ipc.server.connection` events. The seam writes structured logging records and
keeps in-process counters; it does not export to an external collector.

`CommandDouble.matches` must reject an `Invocation` whose `command` differs from
`CommandDouble.name`. It performs that command-name check before expectation
matching and must not invoke expectation matching for a different command. This
prevents a double from accepting an invocation owned by another command.

### Domain values and IPC wire payloads

`Invocation`, `Response`, `PassthroughRequest`, and `PassthroughResult` are
transport-independent values in `cmd_mox.domain`. The IPC package re-exports
them for compatibility, while `cmd_mox.ipc.wire` owns conversion between those
values and JSON-ready payloads. Keep payload dictionaries at that transport
boundary; domain code must not depend on IPC encoding.

Decoding treats every payload as untrusted. `decode_invocation`,
`decode_passthrough_result`, `decode_passthrough_request`, and
`decode_response` check each field against the dataclass annotation and raise a
single `WireFormatError` for a wrong type, a missing or unknown field, or a
malformed nested directive. `response_from_payload` is a strict compatibility
alias for `decode_response`. Error messages name a field path and an expected
type only; they must never include received values, payload-supplied field
names, environment keys, environment values, or list elements. Unknown fields
are reported by count rather than by name. A present, non-null `passthrough`
value must decode in full: dropping a malformed directive would make the shim
treat it as an ordinary response and skip the real command. The shared pipeline
maps `WireFormatError` to the existing `invalid_request` outcome with the
`ValidationError` category and a fixed rejection frame.

`cmd_mox.ipc.json_utils.decode_json` is the single JSON entry point for both
requests and replies. It rejects duplicate keys in any object at any depth, so
a later value cannot silently replace an earlier one before decoding. Parser
failures, including oversized integer strings and excessive nesting, become a
bounded `JSONParseError`; callers translate that into a fixed parse rejection
rather than letting `ValueError` or `RecursionError` escape.

`cmd_mox.response_policy` merges `with_env()` overrides into `Invocation.env`
before the handler runs, and validates expectation environments. It is the only
import location for `ResponseStrategy`, `apply_expectation_env`, and
`select_response_strategy`.
`cmd_mox.response_strategy.execute_handler(double, invocation)` runs the
handler without accepting overrides and without modifying `os.environ`; the
strategy module no longer re-exports the policy names. The controller then calls
`finalize_response_env(response, overrides)` to merge the overrides into the
response environment.

#### Handler execution boundary

`execute_handler(double, invocation)` no longer accepts an `overrides`
argument. Callers must merge any `with_env()` overrides into `invocation.env`
before calling it. `temporary_env()` restores only the keys in its mapping, so
a context for one set of keys leaves unrelated environment changes intact.

### Unix server-base selection

`IPCServer` defers Unix server-class selection until backend creation. Its
cached `_inner_server_cls()` factory asks the cached
`resolve_unix_server_base()` accessor for the platform base class, then creates
the inner server class. The resolver prefers
`socketserver.ThreadingUnixStreamServer`; when only `UnixStreamServer` exists,
it composes that class with `ThreadingMixIn`. On Windows the resolver returns a
placeholder whose construction raises `RuntimeError`, while a platform with
neither Unix server class raises `RuntimeError` during resolution. Both caches
retain a successful result for the process lifetime. A resolution failure is
not cached, so a later backend start retries resolution. Direct resolver calls
have no observability side effects. The server's backend-creation boundary
emits bounded `ipc.backend_selection` events for native or compatibility
selection, cache hits and misses, unsupported platforms, Windows rejection, and
backend-construction failures. Events use fixed selection and error categories;
they never include socket paths or exception messages.

### Callback server construction

`_CallbackServerBase` in `cmd_mox/ipc/_server_core.py` owns the constructor
signature shared by the two callback-driven transports: positional
`socket_path`, `handler` and `passthrough_handler`, plus keyword-only `timeout`
and `accept_timeout`. `CallbackIPCServer` (`cmd_mox/ipc/server.py`) and
`CallbackNamedPipeServer` (`cmd_mox/ipc/named_pipe.py`) each inherit from it
and add nothing of their own; neither class defines `__init__`, so both resolve
to `_CallbackServerBase.__init__`.

The constructor pairs the two callbacks into an `IPCHandlers` and forwards the
two timeout keywords to the base constructor. There is no separate
`TimeoutConfig` or wiring adapter, and validation happens once in
`_BaseIPCServer.__init__` after each transport has run its platform guard.

The inherited constructor calls `super().__init__(...)`, so the next class in
each transport's method resolution order receives the base-server arguments. For
`CallbackIPCServer` that is `_BaseIPCServer.__init__`, because `IPCServer`
defines no `__init__` of its own. For `CallbackNamedPipeServer` it is
`NamedPipeServer.__init__`, which enforces its Windows-only guard and derives
the pipe name before delegating. This is observable: constructing
`CallbackNamedPipeServer` on Linux raises
`NamedPipeServer is only available on Windows` from the `super()` call inside
`_CallbackServerBase.__init__`, before the timeouts are validated.

The `_stop_backend` hook takes a non-optional backend.
`_ServerLifecycle.stop()` calls the hook only when a backend instance exists,
so a server that never started never passes `None`. Implementations may
therefore dereference the argument unconditionally: `CallbackIPCServer` calls
`server.shutdown()` and `server.server_close()`, while
`CallbackNamedPipeServer` calls `server.stop()` and
`server.join_clients(self.timeout)`.

A further callback-driven transport should subclass `_CallbackServerBase` with
its backend type rather than restating the constructor signature.

### Named-pipe backend selection

Both endpoints of a named-pipe exchange reach `pywin32` through an injected
backend rather than through module globals of their own. `NamedPipeBackend`, in
`cmd_mox/ipc/windows.py`, is the port: a `typing.Protocol` covering the pipe
lifecycle, the event handles, the overlapped read and write paths, opening the
client end (`open_pipe`) and waiting for a busy pipe (`wait_named_pipe`),
synchronous file I/O, and handle closure. Handles, buffers, and overlapped
structures stay opaque `object` values because they are created by the port and
only ever passed back to it.

The port deliberately exposes no `win32file` or `pywintypes` module view. An
attribute holding a whole module would let a caller perform raw I/O, and match
a raw error type, outside the operations the port declares, which is the bypass
the seam exists to remove. Instead the shared `read_pipe_message` helper in
`windows.py` takes a chunk reader and the backend's `error` type, and both
endpoints supply a reader built from `cmd_mox/ipc/_overlapped_io.py`. The one
exception, `error`, is the exception type alone rather than a whole module, so
callers can classify a failure without reaching for `pywintypes`.

Two frozen dataclasses keep long Win32 argument lists legible:
`NamedPipeCreateSpec` for `CreateNamedPipe` and `PipeFileOpenSpec` for
`CreateFile`. A port method takes the spec and unpacks it at the call, so
adding a parameter does not lengthen a signature the transport has to thread
through.

`NamedPipeServer._create_backend` constructs `Win32NamedPipeBackend` and passes
it as the keyword-only `backend` argument of `_NamedPipeState`, while
`cmd_mox/ipc/client.py` builds one in `_create_backend`. Those are the
injection points: neither endpoint imports a `pywin32` module at run time. The
adapter, in `cmd_mox/ipc/_win32_named_pipe_backend.py`, binds the guarded
module bindings onto the instance in `__init__` and forwards each port method
to the pywin32 calls it names. Most methods are a single forward; the two that
open a handle are composites: `create_file` forwards one `CreateFile`, and
`open_pipe` forwards `CreateFile` then `SetNamedPipeHandleState`, subject to
the message-read-mode switch. Construction reads the bindings rather than the
class body because they are `None` off Windows, where the module must still
import. `open_pipe` opens with `FILE_FLAG_OVERLAPPED` and switches the handle
to message read mode, and it closes the handle if the mode change fails so a
failed open never leaks it.

The import guard lives once for the package, in `cmd_mox/ipc/windows.py`. The
adapter does not add a second one; it imports what that guard already produced.

Tests inject `FakeNamedPipeBackend`, defined in
`cmd_mox/unittests/_named_pipe_backend_fakes.py`, which lets the transport run
on any platform without replacing `pywin32` module globals. That module also
owns `build_state`, `closed_pipe_handles`, and the `fake_backend`,
`patch_win32`, and `windows_platform` fixtures. The scriptable `pywin32`
doubles live in `cmd_mox/unittests/_win32_fakes.py`: `FakeWin32File`,
`FakeWin32Pipe`, `FakeWin32Event`, `FakeWinError`, the scripted read and write
support (`ScriptedRead`, `ScriptedWrite`, and `resolve_scripted`), `IoCall`,
and the shared trace. `cmd_mox/unittests/_named_pipe_fakes.py` is now a small
re-export facade that keeps existing imports working. The `fake_backend`
fixture creates one and publishes it for `build_state`; `patch_win32` mutates
that instance and still returns its `(file_fake, pipe_fake)` pair; and
`windows_platform` redirects the construction site to the fake so
platform-gated code can run off Windows. Add a new Win32 operation as a port
method in `cmd_mox/ipc/windows.py`, then implement it in both adapters:
`Win32NamedPipeBackend` in `cmd_mox/ipc/_win32_named_pipe_backend.py` and
`FakeNamedPipeBackend` in `cmd_mox/unittests/_named_pipe_backend_fakes.py`.
Extend the relevant fake in `cmd_mox/unittests/_win32_fakes.py`, or the backend
in `_named_pipe_backend_fakes.py` when the operation belongs to the backend
port itself. A transport call that bypasses the backend reintroduces the
module-global dependency the seam exists to remove.

### One overlapped-I/O and cancellation model

`cmd_mox/ipc/_overlapped_io.py` owns the lifecycle both endpoints share:
`run_overlapped` checks the deadline, creates the overlapped structure and its
event, issues the operation, treats `ERROR_IO_PENDING` (returned _or_ raised)
as still in flight, waits on the operation event and, on the server, the
shutdown event for the remaining budget, and on expiry or shutdown cancels the
operation with `cancel_io` and drains it before the buffer is released. The
drain polls `poll_overlapped_result` (a non-blocking `GetOverlappedResult`) for
a short grace, which is where a cooperative cancellation settles and the caller
reports promptly. Win32 requires the `OVERLAPPED` and its buffer to stay valid
until the operation completes, so if the grace expires with the operation still
pending the drain falls back to a blocking `get_overlapped_result` rather than
freeing memory the kernel might still touch: an uncooperative driver can delay
the report, but cannot corrupt memory. The event is closed on every path.
`read_overlapped_chunk` and `write_overlapped_message` build the request read,
reply write, reply probe read, and client write on top of it, and
`write_overlapped_message` checks that the completed write transferred the
whole payload.

The client used to run its I/O on a helper thread and cancel a blocked
`ReadFile` with `CancelSynchronousIo`, which meant a thread per operation, an
outcome dict, and a sentinel. It now issues, waits, cancels, and drains on the
calling thread like the server, so the two ends share one cancellation model
and no worker can be left holding the handle. `_cancel_and_drain` polls for a
short grace so a cooperative cancellation reports the timeout promptly, then
falls back to a blocking `get_overlapped_result`: an uncooperative driver
delays the report but cannot have its buffer freed underneath it.
`OverlappedCancelled` is the single cancellation signal; the transport
translates it to the shared `TimeoutError` at its boundary.

The real adapter is tested too. `Win32NamedPipeBackend` would otherwise be
uncovered on POSIX, because every transport test injects the fake, and an
unexercised adapter drags the repository's line-coverage ratchet down for code
that only runs on Windows. `test_win32_named_pipe_backend.py` patches recording
stand-ins for the four modules onto the adapter's namespace and asserts that
each port method forwards to the one pywin32 call it names, with the arguments
in call order. That keeps the adapter honest on any platform and costs no
Windows runner.

## IPC resource bounds

`cmd_mox/ipc/_limits.py` owns the transport-neutral bounds both IPC transports
enforce: `MAX_ACTIVE_CLIENTS` (64), `MAX_MESSAGE_SIZE` (8 MiB),
`DEFAULT_READ_CHUNK_SIZE` (64 KiB), the validated `ReadBounds` base, and
`validate_read_bounds`. It imports no transport and no `pywin32` module, so the
bounds are importable and testable on any platform. The Windows-specific
modules import those names under their established public spelling, so
`cmd_mox.ipc.windows` and `cmd_mox.ipc.named_pipe` keep their existing import
surface. The
[design document](python-native-command-mocking-design.md#unix-socket-resource-bounds-2026-11-17)
records the full contract.

`socket_utils.read_until_eof` enforces the message cap for the Unix client and
server, and `ReadOptions` carries its configuration. The named-pipe transport
reads through `windows.read_pipe_message` with `PipeReadOptions`, which
inherits the same validated bounds. The Unix read uses one non-renewing
deadline: before each receive it asks the injected `remaining_time` callable
for the time left and applies that as the socket timeout, so trickled bytes
cannot extend the budget. Each receive requests at most the remaining byte
budget plus one, which turns the call at the limit into a one-byte EOF probe: a
payload of exactly `max_bytes` followed by EOF succeeds, and one further byte
proves the message is oversized. Both readers drop a buffered prefix before
raising `MessageTooLargeError`, so the error and the caller retain byte counts
only.

`ClientSlot` and `acquire_client_slot` account for admitted clients. The accept
path acquires one permit without blocking, and a failed acquisition means the
capacity is exhausted, so the connection is refused without starting a worker.
A permit is released at most once: `ClientSlot.release` latches under a lock,
the Unix `shutdown_request` returns its permit in a `finally` block, and the
named-pipe worker releases its permit in the handler's `finally` block. The
accept path releases the permit itself when the worker thread cannot start.

`PipeReadOptions` keeps the positional argument order it had before it
inherited from `ReadBounds`: `chunk_size` first, `max_bytes` second. Dataclass
inheritance places base-class fields before subclass fields, so `ReadBounds`
declares `chunk_size` before `max_bytes`, and that order is a compatibility
contract for every positional caller. The
[named-pipe resource bounds](python-native-command-mocking-design.md#named-pipe-resource-bounds-2026-08-28)
record the matching Windows contract.

## Skylos dead-code policy

Treat a Skylos report as genuine dead code until a runtime caller has been
verified. Remove confirmed dead code. For a confirmed false positive that
cannot be represented as an ordinary static reference, first add a precise
typed entry-point rule to `[[tool.skylos.dead_code.entrypoints]]`. Add a named
exception to `[tool.skylos.whitelist.documented]` in `pyproject.toml` only when
an entry-point rule cannot model the verified boundary. Every exception must
name its verified runtime caller in a caller-specific reason. Group symbols
only when the same caller or lifecycle reaches all of them; otherwise, use
separate entries. Do not add unexplained exceptions or use the allow list to
avoid a removal. The `--no-grep-verify` configuration is intentional: test
references must not keep production symbols live in the blocking scan.

For a verified false positive that cannot be modelled with an entry-point rule,
use the command-first helper:

```bash
make skylos-allow SYMBOL=handler REASON="Loaded by plugin registry"
```

The target hands both variables to `df12-skylos allow`, which requires
non-whitespace values and records the symbol and reason. `SYMBOL` avoids WSL's
caller-owned `NAME` environment variable. Each read-modify-write is serialized
by the command on the ignored repository-local `.pyproject.toml.df12.lock`. The
command refuses wildcard, dotted and keyword symbols; a qualified symbol
belongs in a typed entry-point rule instead. Treat the helper as a reviewed
write: retain the matching `[tool.skylos.whitelist.documented]` entry in
`pyproject.toml`, with a caller-specific reason, and never use it to avoid
removing genuine dead code.

When a runtime entry point is reached through a cached factory, declare the
precise function and generated class types in
`[[tool.skylos.dead_code.entrypoints]]`, and name the factory or lifecycle that
reaches them in each reason. Run `df12-skylos validate-config` (through the
`$(SKYLOS)` macro) after changing these rules.

Skylos does not follow attribute calls made through inherited mixin state, so
four typed `[[tool.skylos.dead_code.entrypoints]]` rules document the real
callers. Three name a mixin caller: `RejectionLedger.record` records fail-fast
rejections for `_DispatchRuntime._reject_mock_invocation`,
`RejectionLedger.first` is read by
`_VerificationRuntime._raise_first_rejected_mock_call`, and
`PassthroughCoordinator.mark_recorded` is called by
`_DispatchRuntime._handle_passthrough_result`. The fourth,
`PassthroughCoordinator.reset`, is called by `CmdMox._start_ipc_server`, which
reaches `reset()` through the inherited coordinator attribute rather than
through a mixin method.

Skylos parses source with the AST implementation of its own runtime. The tool
environment therefore pins Python 3.14 (`python = "3.14"` in
`[tool.df12_skylos]`) to prevent newer syntax from producing phantom findings.

The blocking scan targets the production roots in `[tool.df12_skylos]` only,
excludes the paths in `[tool.skylos] exclude` from the liveness graph, and
enables strict gate mode. Investigate every finding; remove genuine dead code
and record only verified false positives.

## Code-duplication gate

The final lint tier runs [nose](https://github.com/corca-ai/nose), the Rust
`nose-cli` clone detector, behind the installed `df12-duplication` command from
[df12-python-lints](https://github.com/leynos/df12-python-lints).
Nose is not the Python test framework of the same name on PyPI. The decision to
adopt the gate and its exception format are recorded in
[ADR 002](./adrs/adr-0002-code-duplication-gate.md); the command's behaviour,
tests, and benchmarks live in df12-python-lints, and CI runs it through
`make lint`.

Run it on its own with:

```bash
make duplication
```

The scan, its channels and its size floor are configured in `[tool.nose]` in
`pyproject.toml`. `roots` names the production Python surface, `exclude` skips
the packaged unit tests, and all three detection channels are pinned explicitly
so a change to nose's defaults cannot widen or narrow the gate unnoticed. The
`min-size` floor counts nose intermediate-language (IL) tokens, not Python
lines or abstract syntax tree nodes.

Exclusions are matched relative to each configured root, not to the repository
root. `unittests/*` therefore names `cmd_mox/unittests/`; the repository-root
form `cmd_mox/unittests/*` would match nothing and silently scan the test tree
instead.

The gate adjudicates every family in the report: `top = 0` asks nose for all of
them, and concordat's `python-duplication-gate` rule (NS-001) requires it. Do
not raise thresholds or cap the report to reach a green build. The control scan
recorded in ADR 002 predates `top = 0` and only shows the old budget was not
saturated when it was taken.

### Recording an exception

When duplication is intentional, record it with a written reason:

```bash
make duplication-allow FIRST='cmd_mox/a.py::run' SECOND='cmd_mox/b.py::run' \
  REASON="Two independent transport implementations must not share a base."
```

An entry is a TOML `[[tool.duplication_gate.allow]]` block with either one
`unit` key or several `members` keys, never both, plus a non-blank `reason`. A
key is a repository-relative POSIX path matched as a full glob, optionally
suffixed `::name` to require the exact unit name nose reported. A `::name` key
never matches an unnamed fragment. `FIRST`, `SECOND` and `REASON` are read only
from the make command line, so an ambient environment variable of the same name
cannot create an exception. `SECOND` is a whitespace-separated list, each word
becoming its own `--second` for families with more than two members, so a key
containing spaces cannot be passed through the target. `make duplication-allow`
installs the detector first, because `df12-duplication allow` runs it and
refuses a set of keys that covers no currently reported family; to change the
reason of an entry that no longer matches a report, edit `pyproject.toml`
directly.

An entry silences a family only when every location in that family matches one
of its keys. Partial coverage from several entries does not combine, and a new
copy in an unlisted file blocks the build. Keys name locations, not line
numbers or detector identifiers, so moving code does not invalidate an
exception and regenerating the report does not renumber one.

Prefer explicit paths and names. A path-only key is a glob that also covers
future locations in its scope; justify that scope in the reason and do not
describe the entry as protection against every new clone. Never use a
repository-wide wildcard, mass-generated reasons, or an automatic allowlisting
of the initial scan. No exceptions were copied from the reference repository;
each one here was adjudicated against this tree.

`cmd_mox/test_doubles.py` and `cmd_mox/_controller_verification.py` each
declare an independent `TYPE_CHECKING`-only import block. A reasoned
`[[tool.duplication_gate.allow]]` entry records why sharing the block would
create a module that exists only to re-export unrelated type names.

The gate prints allow entries that matched no finding. Absence from a capped
ranked report means "unmatched in this scan"; it is not proof the duplication
disappeared, and an entry whose family fell below the ranking budget is still
stale by that definition. Confirm with source inspection, or with an adequately
widened scan, before removing an entry.

### Provisioning

`make duplication` first runs `df12-duplication install`, which downloads the
`nose` release named by `[tool.nose] version` into `.tools/nose` and verifies
it against the digest table shipped in the pinned package; it is a no-op when
the binary is already present and correct. Set `NOSE_BIN` to run a detector
provisioned elsewhere; a relative path resolves against the repository root.
Source compilation never happens, so a missing release artefact fails
provisioning rather than starting a build.

The Makefile's `DUPLICATION` macro runs the command through the vendored
`uv_gate` helper's tool channel, from the same `DF12_PYTHON_LINTS_REF` pin as
the other DF12 tools. Bumping the package means editing that pin and the action
SHA in `.github/workflows/ci.yml`.

Because the command uses POSIX file locking and directory operations, the
supported developer workflow is POSIX, including WSL, and native Windows
operation is not claimed; the Windows CI job does not run the gate.

## Spelling policy

The lint and Markdown gates run `make spelling`, which calls the pinned
`typos-config-builder gate` under Python 3.14. The gate regenerates
`typos.toml` from the shared en-GB-oxendict dictionary and `typos.local.toml`,
then checks spelling and the shared phrase corrections. The generated
`typos.toml` is reviewed and committed. When the authority and the dictionary
cache are both unreachable, the builder falls back to its bundled snapshot and
regenerates `typos.toml` from that, rather than preserving the committed file,
so the gate needs `uv` with Python 3.14 and, on a first run, access to the
builder's Git repository or a warm `uv` tool cache.

The gate reads tracked files only. Add repository-only proper names or quoted
upstream terms to `typos.local.toml`; never edit generated entries in
`typos.toml` by hand.

The `spelling` target runs `uv tool run` directly rather than through
`scripts/uv_gate.py`: the concordat `spelling-config-baseline` rule requires
the builder at a release tag, which the helper's SHA-only pin check refuses, so
that call does not get the helper's environment cleaning or offline-first
policy.

## Episodic lint policy

CmdMox imports its lint posture from
[Episodic](https://github.com/leynos/episodic). The imported policy has four
goals:

- keep Ruff as the fast, broad, first-pass linter;
- use focused Pylint checks for problems that Ruff does not cover as well;
- run a pinned Pylint under uv-managed PyPy 3.12 as an isolated tool; and
- detect unused production symbols with a local, blocking Skylos scan.

The DF12 extension preserves that baseline while adding an isolated CPython
3.14 pass. Its plugin is deliberately configured separately so baseline Pylint
debt cannot hide DF12 house-style and suppression-explanation checks.

The policy is adapted for CmdMox rather than copied blindly. CmdMox targets
Python 3.12 in `pyproject.toml`, while Episodic targets a newer interpreter.
Unsupported Ruff selectors are omitted, and the existing CmdMox baseline is
made explicit so the imported lint architecture can land without unrelated
behavioural refactors.

## `pyproject.toml` lint configuration

Most lint policy lives in `pyproject.toml`.

### Ruff tables

- `[tool.ruff]` sets shared Ruff behaviour, including `line-length = 88`,
  `preview = true`, and `target-version = "py312"`.
- `[tool.ruff.lint]` selects the imported rule families. The selection includes
  Pyflakes (`F`), pycodestyle (`E` and `W`), import ordering (`I`), pathlib
  checks (`PTH`), security checks (`S`), pytest checks (`PT`), documentation
  checks (`D` and `DOC`), asynchronous-code checks (`ASYNC`), annotation checks
  (`ANN`), Ruff-specific checks (`RUF`), and Pylint-compatible checks (`PLR`,
  `PLE`, and `PLW`).
- `extend-ignore` records conflicts and the current CmdMox baseline. Entries
  here should be removed when the corresponding code is cleaned up.
- `[tool.ruff.lint.per-file-ignores]` relaxes assertion and parameter-count
  rules in test and step files where pytest and behaviour-driven development
  (BDD) patterns need them.
- `[tool.ruff.lint.mccabe]` and `[tool.ruff.lint.pylint]` define complexity,
  argument-count, boolean-expression, and local-variable thresholds.
- `[tool.ruff.lint.flake8-import-conventions]` bans selected `from` imports
  and sets standard aliases such as `typing as typ` and
  `collections.abc as cabc`.
- `[tool.ruff.lint.flake8-tidy-imports.banned-api]` rejects deprecated
  `typing` collection aliases in favour of built-in collection types,
  `collections.abc`, `collections`, `contextlib`, or `re` as appropriate.
- `[tool.ruff.lint.pydocstyle]` keeps docstrings on the NumPy convention.
- `[tool.ruff.lint.pydoclint]` applies complete-docstring checks without
  requiring boilerplate for intentional one-line private-helper summaries.

### Pylint tables

- `[tool.pylint.main]` enables recursive directory linting and sets the
  module-line ceiling.
- `[tool.pylint.design]` aligns Pylint design thresholds with the Ruff policy
  while keeping a wider legacy allowance where needed.
- `[tool.pylint."messages control"]` disables all messages by default, then
  enables only the selected second-tier checks. `syntax-error` stays enabled,
  so a module the PyPy runtime cannot parse fails the lint instead of being
  skipped silently.

Pylint suppressions follow the same rule as Ruff ones: scoped to one definition
with `# pylint: disable-next=<message>` and justified on the lines above. The
one standing exception is `too-many-public-methods` on `CommandDouble` in
`cmd_mox/test_doubles.py`, whose deliberately wide fluent builder API already
carries the matching Ruff ignore; splitting that DSL across classes to satisfy
a method count would fragment it. `tests/test_pylint_tier_contract.py` holds
the tier's interpreter pin, its Pylint release pin, and the rule that
`syntax-error` stays enabled.

Inline pragmas may name df12 messages that the classic PyPy pass never
registers. For example, the `trivial-attribute-wrapper` pragma in
`cmd_mox/expectations.py` is unknown to that pass, and Pylint reports
`unknown-option-value` (W0012) for the name even under `disable = ["all"]`.
`pyproject.toml` therefore disables W0012 by name for the classic pass, while
`pylintrc-df12.toml` enables it, because that pass registers both the core and
the df12 messages. Every pragma name is still validated exactly once, by the
one pass whose vocabulary is complete, and `tests/test_pylint_tier_contract.py`
pins that split.

The `Makefile` currently supplies `PYLINT_BASELINE_DISABLE` in addition to the
`pyproject.toml` tables. That split is intentional: `pyproject.toml` documents
the desired selected Pylint policy, while the `Makefile` carries the temporary
project baseline required to keep the new tier actionable.

`pylintrc-df12.toml` is the separate configuration for the CPython 3.14 DF12
tier. It loads `df12_python_lints`, analyses the Python 3.12 source baseline,
disables the general Pylint catalogue, and enables the complete DF12 checker
list explicitly. This keeps the DF12 policy auditable and independent of the
temporary PyPy Pylint baseline.

The enforced module ceiling is the DF12 tier's 800 lines, not the 400 that
`[tool.pylint.main]` sets: `Makefile` disables `too-many-lines` for the classic
pass. Coverage of the two test trees differs. `tests/` is an explicit
`PYLINT_TARGETS` entry and carries no `__init__.py`, so Pylint's recursive walk
treats it as a plain directory and checks every module in it; the ceiling does
apply there. `cmd_mox/unittests/` is not covered: `cmd_mox` is a package, so
the walk stops at that package boundary and never descends into the
subdirectory. Keep test modules split by strategy so the ceiling is satisfied
where it is enforced, and treat review as the check for the uncovered tree.

### Skylos tables

- `[tool.df12_skylos]` names the production roots and the tool interpreter.
- `[tool.skylos] exclude` keeps the test trees out of the liveness graph.
- `[tool.skylos.gate]` enables strict failure for unexplained dead-code
  findings.
- `[tool.skylos.whitelist.documented]` stores only reasoned false positives;
  each entry must identify the verified runtime caller.

### Nose and duplication-gate tables

- `[tool.nose]` pins the detector version, the scanned roots, the detection
  channels, the size floor, the reported surface and the report size (`top`).
  Its `version` is the only detector pin.
- `[tool.duplication_gate]` is otherwise empty; each
  `[[tool.duplication_gate.allow]]` entry below it records one reviewed
  exception with its `unit` or `members` keys and a non-blank `reason`.

## Updating lint policy

When changing lint policy:

1. Update `pyproject.toml` or the relevant `Makefile` variable.
2. Document the behaviour change in this guide.
3. Run `make lint`.
4. If Markdown or ADR files changed, run `make markdownlint` and `make nixie`.
5. Remove baseline suppressions when the underlying code has been cleaned up.
6. When bumping the detector, edit `[tool.nose].version`; the pinned
   `df12-duplication` package verifies the download.

Changes that add broad new rule families should explain whether failures are
fixed immediately or recorded as a visible baseline.

## Workflow pins and Dependabot

Dependabot owns the upgrade of GitHub Actions and reusable workflows, including
calls into `leynos/shared-actions`. Contract tests that assert a caller's exact
commit SHA create a lockstep dependency: every time Dependabot opens a bump PR,
the test fails until a human edits the pinned constant to match. That defeats
the purpose of automated dependency updates and turns a routine bump into a
manual chore.

Contract tests may still verify the _shape_ of a reusable-workflow caller. They
must not verify the specific SHA value.

- Do assert the workflow references the correct reusable workflow path.
- Do assert the ref is pinned to a full 40-character commit SHA, not a
  mutable branch such as `main` or `rolling`.
- Do assert the expected `on:` triggers, least-privilege `permissions:`, and
  the inputs the caller relies on.
- Do not hard-code the current SHA value as an expected string. Match it with
  a pattern instead.
- Do not fail a test purely because Dependabot bumped the pinned SHA.

```python
import re

SHA_RE = re.compile(r"^[0-9a-f]{40}$")

def test_uses_pinned_full_sha(caller_step):
    ref = caller_step["uses"].split("@")[-1]
    assert SHA_RE.match(ref), f"expected a 40-hex commit SHA, got {ref!r}"
```

If a workflow's behaviour genuinely depends on a feature only present from a
particular commit onwards, express that as a comment or a changelog note, not
as a test assertion on the SHA string.

## Mutation-testing workflow contract tests

This repository runs scheduled, informational mutation testing through a thin
caller workflow,
[`.github/workflows/mutation-testing.yml`](../.github/workflows/mutation-testing.yml),
which delegates to the shared reusable workflow
`leynos/shared-actions/.github/workflows/mutation-mutmut.yml`. The heavy
lifting — running `mutmut` and summarizing survivors — lives in
`shared-actions`; this repository carries only declarative configuration. The
run is **informational only**: its results never gate pull requests. The
separate contract test does gate pull requests when the caller drifts, as
described below. Survivors are reported through the job summary and
downloadable artefacts so they can be triaged into tests, not enforced as a
blocking check. The mutation targets and test selection themselves are
configured in `[tool.mutmut]` in `pyproject.toml` (`source_paths`,
`pytest_add_cli_args_test_selection`, `runner`).

Mutmut 3.6.0 resolves relative `source_paths` from the process working
directory when recording trampoline hits. Pytester's in-process runner changes
that directory to its temporary project, so tests that execute `cmd_mox` from
another cwd can make the configured `cmd_mox/` path disappear from mutmut's
view. The root `conftest.py` anchors mutmut's relative source paths for each
test and restores them afterwards, before mutmut scans mutation targets. Its
`run_nested_pytester` fixture also restores the outer invocation directory and
pins the inner run's configuration and root to pytester's project. Use this
fixture for every nested in-process pytester test that executes `cmd_mox` code.
Tests that specifically exercise subprocess behaviour should pass `-c`,
`--rootdir`, and `--confcutdir` tied to pytester's project so configuration
discovery stays within its temporary root.

Use the `isolated_pytester_config_args` fixture when a nested run must ignore
the outer checkout's configuration but does not need the full nested runner.
Its builder takes the config path and returns the `-c`, `--rootdir`, and
`--confcutdir` arguments; it never writes a file. Ask `ensure_pytester_ini` for
the path first: it returns the `tox.ini` the test authored, creating an empty
one only when none exists, so the write happens at a visible call site. The root
`conftest.py` also installs a mutmut-only compatibility alias: mutmut 3.6 reads
`pytest.Item._nodeid`, which pytest 9 removed.
`tests/_mutmut_pytest_compat.py` restores it as a read-only property over
`nodeid`, but only while `mutmut` is imported and the alias is absent, so an
ordinary test run keeps pytest's public interface.

Two more mutation-only accommodations live beside that alias. Mutmut rewrites
every mutated module to read its configuration when imported, and the reader
looks only at the process working directory. Pytester subprocesses run from
their temporary project and inherit the parent's `mutants/` directory on
`PYTHONPATH`, so `write_mutmut_pytester_config` in
`cmd_mox/unittests/pytest_plugin_module_utils.py` writes a `setup.cfg` naming
the absolute, percent-escaped source path beside the subprocess project. It
writes nothing outside a mutation run. Mutmut also runs its statistics suite
and clean suite as two `pytest.main` sessions in one process; Hypothesis's
`differing_executors` check reads the second session's fresh test instance as a
different executor, so the compatibility module loads a profile that disables
just that check and the Hypothesis deadline while `MUTANT_UNDER_TEST` is set.
The deadline is a timing bound, not a behavioural one; one trip in a heavily
loaded fork aborts the whole mutation baseline.

`cmd_mox/unittests/_windows_path_fakes.py` supplies the `ctypes` and
`kernel32.GetShortPathNameW` double used by the Windows environment tests. It
mirrors the buffer contract (required size including the terminator, copied
length excluding it), captures the last error only when `use_last_error` is
requested, rejects a retry that does not grow the buffer and an `argtypes`
tuple longer than the call, and treats a null path as an invalid parameter.
Tests can therefore exercise the FFI, growth, and error paths on any host.

Reproduce the clean baseline and mutation run with:

```bash
uv run --python 3.13 --with mutmut==3.6.0 mutmut run
```

The sandbox is a copy, not a checkout. Mutmut copies `source_paths`,
`also_copy`, and a fixed set of test directories into `mutants/`, then runs the
suite there through `uv run`. A repository file a test reads must therefore be
listed in `also_copy`; the committed spelling policy (`typos.local.toml`) is
copied for that reason. `tests/test_mutation_sandbox_contract.py` pins that
property. `README.md` is listed in `[tool.mutmut].also_copy` for the same
reason: `tests/test_documentation_examples.py` reads it during mutmut baseline
collection.

The committed test selection (`["tests/", "cmd_mox/unittests/"]`) cannot
collect the documentation examples in the mutmut sandbox: each executed example
runs in a child process started from a temporary working directory, where the
mutmut trampoline cannot find `pyproject.toml`. The named-pipe mutation audit
therefore uses the in-process named-pipe suites locally.

To run that audit, temporarily set `pytest_add_cli_args_test_selection` under
`[tool.mutmut]` to the in-process suites, then run the pinned mutmut command:

```bash
uv run --python 3.13 --with mutmut==3.6.0 \
  mutmut run "cmd_mox.ipc.named_pipe.*"
```

The selection is `cmd_mox/unittests/test_named_pipe_server_lifecycle.py`,
`test_named_pipe_connection.py`, `test_named_pipe_state_helpers.py`,
`test_named_pipe_accept_loop.py`, `test_named_pipe_worker.py`,
`test_named_pipe_message_bounds.py`, `test_named_pipe_read_chunk.py`,
`test_named_pipe_read_wait.py`, `test_named_pipe_dispatch.py`,
`test_named_pipe_admission.py`, and `test_named_pipe_join_properties.py`.
Restore the committed selection after the audit.

The platform deprecation tests keep their warning-count, category and message
assertions under mutation, but omit the fixed `stacklevel` caller attribution,
because the trampoline necessarily inserts frames between the helper and its
caller.

The gated documents are also read at collection time: `DOCUMENTS` in
`tests/helpers/documentation_examples.py` names `README.md`,
`docs/users-guide.md`, and `docs/v0-3-0-migration-guide.md`, and the example
gate loads them while the sandbox suite is imported. An uncopied document
therefore aborts the mutation baseline before any mutant runs. `README.md` is
listed in `also_copy` for that reason, and
`test_gated_documents_are_copied_into_the_sandbox` in
`tests/test_mutation_sandbox_contract.py` requires every gated document to be
covered by an `also_copy` entry.

The workflow runs in two modes. A **daily schedule** fires a change-scoped run
that mutates only the source files touched within the detection window, so
quiet days are cheap no-ops. A **manual dispatch** (the Actions "Run workflow"
control) mutates the whole package; select a branch in that control to exercise
a feature branch.

When mutation execution fails, the shared workflow uploads a
`mutation-failure-diagnostics-mutmut` artefact containing `stdout.log`,
`stderr.log`, and `metadata.json`. The capture wraps mutmut startup and the
clean baseline, so a failure before `mutation-mutmut-results.txt` or
`mutants/mutmut-stats.json` exist still leaves actionable evidence. Each stream
retains its first 512 KiB; later bytes are drained and discarded, and
`metadata.json` records the bytes seen, saved, and truncated together with the
command's exit status. The diagnostic upload is independent of the result and
statistics upload, and a missing or incomplete capture fails the verification
step rather than being ignored. A no-change run remains an intentional skip and
produces no failure diagnostics. A hard job cancellation can stop the job
before the upload step runs, so diagnostics after hard cancellation are
best-effort.

The caller passes three configuration inputs:

- `paths` — set to `cmd_mox/`, the change-detection glob that decides whether
  a scheduled run has anything to mutate. CmdMox uses a flat layout, so the
  mutable source lives directly under `cmd_mox/` rather than under `src/`.
- `module-prefix-strip` — set to an empty string, because the flat layout has
  no package prefix to strip when mapping mutated files back to import paths.
- `timeout-minutes` — set to `240`, because a manual dispatch mutates the whole
  package (about 6,000 mutants) and the shared 90-minute default ends the step
  mid-run. The job ceiling remains 360 minutes.

The `uses:` reference pins the shared workflow to a full 40-character commit
SHA rather than a branch or tag, so a force-push upstream cannot silently
change what runs here. The contract test asserts only that the pin is a full
commit SHA, not a particular value, so Dependabot bumps it automatically
without any accompanying test edit.

Because the caller is configuration rather than code, a contract test in
`tests/test_workflow_contract.py` pins the shape it must uphold, failing the
pull request when the caller drifts — repointing the pin at a branch, widening
the token scope, or dropping a configuration input — rather than letting the
breakage surface only in a scheduled run. The test module self-skips when the
workflow file is absent. The mutation sandbox copies `.github/`, so this
contract remains part of its clean baseline. Run it locally with:

```bash
uv run pytest tests/test_workflow_contract.py -v
```

The test validates:

- the `uses:` reference targets `mutation-mutmut.yml` pinned to a full commit
  SHA;
- the `with:` block carries exactly `paths: cmd_mox/`,
  `module-prefix-strip: ""`, and a suite-sized `timeout-minutes`, nothing more
  and nothing less;
- job permissions are least-privilege (`contents: read`, `id-token: write`)
  and the workflow-level default token scope is empty;
- `concurrency` serializes runs per ref without cancelling one in progress;
  and
- the triggers keep the daily schedule and a plain `workflow_dispatch` with
  no inputs.

## Publishing a release

The release workflow publishes pure-Python source distributions and wheels to
PyPI, then reconciles the GitHub Release with PyPI. The decision and its
trade-offs are recorded in [ADR 003](./adrs/adr-0003-release-pipeline.md).

To publish a release:

1. Set `project.version` in `pyproject.toml` to the release version and commit
   that change.
2. Create and push the matching version tag, for example `vX.Y.Z`. The version
   check compares the tag and project version as exact strings after removing
   the leading `v`.
3. Watch the workflow graph. `check-version` and `build-dist` run first;
   attestation, the draft GitHub Release and PyPI publication follow before the
   GitHub Release is published.
4. Before PyPI publication, the draft retains the complete canonical sdist,
   wheels and the provenance bundle that covers them. Source priority remains
   PyPI, GitHub Release, then the local build, and existing GitHub assets are
   never overwritten. If a run needs retrying, re-run only its failed jobs so
   they reuse the attested `release-dist` from the original run. A full rerun
   builds new distributions but reuses the pair retained on the draft. This
   keeps a wheel from a retry from being paired with an sdist already accepted
   by PyPI. One provenance bundle must cover the complete canonical set; if the
   original pair or its matching bundle is unavailable, the workflow fails
   before another PyPI upload. The final job waits for PyPI to list every
   distribution before publishing the GitHub Release. If final digest
   verification detects a conflict, the GitHub Release remains an unpublished
   draft; assets uploaded during that attempt can remain attached to the draft.
   If only part of the seed reached the draft and PyPI accepted no
   distribution, re-run the failed jobs to reuse the original `release-dist`.
   If the retained pair is defective and PyPI accepted no distribution, remove
   the draft's distributions and matching bundle, then run the whole workflow
   again. After PyPI accepts any distribution, advance `project.version` and
   cut a new tag for corrected bytes because PyPI reserves uploaded filenames
   permanently.
5. Verify the provenance attestations for the sdist and each wheel against the
   `leynos/cmd-mox` repository. The release includes the Sigstore bundle from
   the build run that attested those bytes.

For screen readers: For each distribution filename, the workflow uses PyPI's
bytes when the filename is already there. Otherwise, it uses matching bytes
from the GitHub Release and carries them to PyPI when needed, or selects the
local attested bytes when neither destination has the filename. Before PyPI
publication, the draft retains the complete canonical distribution set and the
single provenance bundle that attests those bytes. PyPI skips existing
filenames and uploads only the rest. The workflow waits for new files to appear
in the index, then compares SHA-256 digests. A mismatch fails safely. A match
allows the workflow to upload any missing GitHub Release assets and publish the
GitHub Release.

```mermaid
flowchart TD
    accTitle: Idempotent release asset reconciliation
    accDescr {
      Retain the canonical distributions and their single provenance bundle
      on the draft before PyPI publication. For each filename, prefer PyPI
      bytes, then existing GitHub Release bytes, then local attested bytes.
      Skip PyPI uploads for existing filenames; carry GitHub bytes to PyPI when
      needed or publish local bytes, then wait for the PyPI index. Compare
      PyPI and GitHub SHA-256 digests and fail safely on a mismatch. On a match,
      verify the matching provenance bundle, upload missing GitHub assets,
      retain or attach the bundle, and publish the GitHub Release.
    }
    A[Attested sdist and wheel] --> A2[Retain pair and bundle on draft]
    A2 --> B{Filename already on PyPI?}
    B -- Yes --> C[Use PyPI bytes]
    B -- No --> D{Filename already on GitHub Release?}
    D -- Yes --> E[Use existing GitHub bytes]
    D -- No --> F[Use local attested bytes]
    C --> G[Skip PyPI upload]
    E --> H[Carry bytes to PyPI if needed]
    F --> I[Publish to PyPI]
    G --> J{PyPI and GitHub SHA-256 match?}
    H --> J
    I --> K[Wait for PyPI index]
    K --> J
    J -- No --> L[Fail safely]
    J -- Yes --> V[Verify matching provenance bundle]
    V --> M[Upload only missing GitHub assets]
    M --> N[Retain or attach provenance bundle]
    N --> O[Publish GitHub Release]
```

_Figure: Draft retention, PyPI-first source selection, digest and provenance
verification, and GitHub Release publication._

### Release tooling

[`scripts/release_assets.py`](../scripts/release_assets.py) contains the pure
reconciliation decisions. Its immutable `State` records local, PyPI, GitHub,
and provenance inventories. Its `Plan` selects each filename's canonical source
in PyPI, GitHub Release, then local-build order, and lists only missing
uploads. Existing assets are never overwritten. The CLI adapter in
[`scripts/release_assets_cli.py`](../scripts/release_assets_cli.py) loads those
inventories from files, executes the selected copy or removal steps, and
reports workflow outputs. The `draft-release` seed and `publish-release` stage
steps use [`scripts/stage_github_assets.sh`](../scripts/stage_github_assets.sh)
to carry forward existing bytes, stage only missing assets and verify
provenance before either upload.

Every CLI command requires `--publish` and `--assets`. The remaining options
are required by the commands that read them:

| Command              | Additional inputs                                                                      | Result                                                                                                               |
| -------------------- | -------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `carryover`          | `--bundles`                                                                            | Prints existing distribution and provenance filenames to carry forward.                                              |
| `attestation-checks` | `--index`, `--bundles`, `--github-files`, `--purpose`; for GitHub, `--output`          | Prints digest-matched artefact and bundle pairs for the workflow's signature checks.                                 |
| `stage-pypi`         | `--index`; with publication work, `--bundles`, `--github-files`, `--verified-subjects` | Removes names already on PyPI, stages GitHub bytes where needed, and writes the `remaining` flag to `GITHUB_OUTPUT`. |
| `fetch-github`       | `--index`                                                                              | Prints PyPI download rows for missing GitHub Release assets before provenance checks.                                |
| `stage-github`       | `--index`, `--bundles`, `--github-files`, `--output`, `--verified-subjects`            | Stages verified local or PyPI bytes and writes the `pending` flag to `GITHUB_OUTPUT`.                                |
| `check-fetched`      | `--index`, `--output`                                                                  | Checks downloaded files against the PyPI index digests.                                                              |
| `missing-pypi`       | `--index`                                                                              | Prints distribution names still absent from the latest PyPI index.                                                   |
| `verify`             | `--index`, `--bundles`, `--github-files`, `--output`, `--verified-subjects`            | Confirms matching PyPI and GitHub digests and verified provenance coverage.                                          |

_Table 4: Inputs and results for the release asset commands._

The release workflow invokes the adapter as
`python3 -m scripts.release_assets_cli`. Before trusting a current or retained
bundle's subjects, its Bash steps run `gh attestation verify` against each
matching distribution and require the cmd-mox release workflow as signer. The
steps pass only successful bundle/name/digest rows to the adapter through
`--verified-subjects`. Its separate
[`scripts/release_version.py`](../scripts/release_version.py) compares
`TAG_VERSION` with `project.version` from `pyproject.toml` exactly, then reports
`prerelease=true|false` through `GITHUB_OUTPUT`. Each staging run takes a
fresh inventory snapshot, so retries can skip filenames already published.

[`scripts/fetch_pypi_index.sh`](../scripts/fetch_pypi_index.sh) fetches the PEP
691 index. Its initial lookup makes up to six attempts, retrying transport
failures, HTTP 429, and 5xx responses; HTTP 404 represents an empty project
index. After publication, the script makes up to ten attempts and waits for the
index to list every expected filename before GitHub publication can continue.
It writes the final attempt count and HTTP status to `GITHUB_OUTPUT`.

The
[`pure-python-wheel` composite action](../.github/actions/pure-python-wheel/action.yml)
accepts `python-version`, `out-dir`, and `artifact-name`, and exposes
`build-dir` for the isolated build output. It runs plain `uv build`, fails
unless it finds exactly one `.tar.gz` sdist and at least one `py3-none-any`
wheel, and uploads both formats with `if-no-files-found: error`. The
[`release workflow`](../.github/workflows/release.yml) uses this action before
attesting the distributions and handing them to later jobs as `release-dist`.
The design rationale and operating decision are recorded in
[ADR 003](./adrs/adr-0003-release-pipeline.md).

The first automated release must use a numeric release segment later than
`0.2.0`. The version check rejects older versions and `0.2.0` pre-release,
post-release and local variants before attestation or publication. PyPI already
contains the manually uploaded `0.2.0` wheel and source distribution, so
another publication of those filenames is a no-op there. The existing GitHub
Release does not contain the sdist or provenance bundle from this workflow.

### Release publishing settings

The GitHub repository needs an environment named `pypi`. Its deployment branch
policy must be a tag policy restricted to `v*.*.*`.

The PyPI project `cmd-mox` needs a Trusted Publisher configured with these
values:

| Setting           | Value         |
| ----------------- | ------------- |
| Owner             | `leynos`      |
| Repository        | `cmd-mox`     |
| Workflow filename | `release.yml` |
| Environment name  | `pypi`        |

_Table 5: GitHub Trusted Publishing settings for the `cmd-mox` project._

For a local release build, run `make build-release`. The target uses `uv build`
to create the source distribution first and then build the wheel from it in
`dist/`.

## Running uv through the helper

Every `uv` call in the Makefile goes through `scripts/uv_gate.py`, a copy of
the helper in
[shared-actions](https://github.com/leynos/shared-actions/tree/main/uv_gate),
with two exceptions, which do not use the helper: the spelling baseline
requires typos-config-builder at a release tag to be called directly; and
`uv build` builds release artefacts in its own environment. The helper cleans
the environment, uses the global uv cache, runs offline first, and goes online
at most once, only when uv proves a cache entry, a managed Python or a Git
source is missing. The copy is vendored byte for byte and is never edited in
place: the concordat `uv-gate-baseline` rule audits its digest, so the
repository's file-length and scripting-stack conventions do not apply to it,
and Ruff excludes it. `make prepare` installs the locked environment, and every
gate that runs the project depends on it. A caller's `UV=/path/to/uv` is
honoured by putting that uv's directory on `PATH`, so the executable must be
named `uv`. A Git-sourced tool that is not cached yet needs uv 0.11.28 or
newer; with an older uv, running the tool once with `uvx` warms the cache.
`uv.lock` changes only through a manual `uv lock`; the gates never change it.
