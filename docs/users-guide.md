# User Guide

For CmdMox workflows, fixtures, and API details, see the
[detailed usage guide](usage-guide.md).

For installation from PyPI, its source distribution and wheel, and the
provenance bundle included with GitHub Releases, see
[Getting started](usage-guide.md#getting-started).

## Expectation ordering

Expectations are unordered by default. `in_order()` adds an expectation to the
ordered sequence, and `any_order()` removes it. Both methods are available on
the double and on `double.expectation`, and both forms set the same flag.
Verification uses double creation order, so toggling the flag never repositions
a double, and an ordered `times(n)` expectation occupies `n` consecutive slots.
`double.in_order()` raises `ExpectationConfigurationError` when a bounded
journal already discarded that command's stub calls; direct
`double.expectation.in_order()` defers that check to verification. See
[controller configuration and journals](usage-guide.md#controller-configuration-and-journals)
for the bounded-journal details, and the
[fluent API reference](usage-guide.md#fluent-api-reference) and
[Spies and passthrough mode](usage-guide.md#spies-and-passthrough-mode) for the
full rules.

Replay matches follow the same recording rule as other dispatch paths: mocks
and spies record the call, and stubs do not. A strict replay mismatch raises
before recording, so it leaves no history.

Earlier releases ignored `double.expectation.in_order()` and
`double.expectation.any_order()`. They now take effect, so a test that relied
on the ignored flags may fail verification. The
[expectation ordering migration note](expectation-ordering-migration-note.md)
explains how to update those tests.

## Expectation counts

`times(count)` and its alias `times_called(count)` require a command to run
exactly `count` times. `count` must be a non-negative `int`: booleans, floats,
strings, and `None` raise `TypeError`, and negative values raise `ValueError`,
when the expectation is configured. A zero count means the command must not run
at all.

Counts are enforced for mocks and for spies that set one explicitly. A spy
stays observational unless you set a count; an uncounted spy's total is not
checked, except that `in_order()` expands the expectation to its count (one by
default), so an ordered spy must still be invoked exactly that many times in
sequence. Stubs are intentionally non-strict and ignore counts. Count
violations, including a zero-count command that ran, are reported by `verify()`
rather than at the moment of invocation.

Earlier releases accepted these count setters on spies but did not enforce the
total. A test that set a spy count and relied on it being ignored now fails
verification: remove the count to keep the spy observational, or make the
expected number of calls. The
[fluent API reference](usage-guide.md#fluent-api-reference) documents the full
rules, and the
[expectation count migration note](expectation-count-migration-note.md)
explains how to replace invalid counts and update tests that relied on
permissive explicitly counted spies.

## Flexible arguments with comparators

`with_matching_args()` accepts a literal string for exact equality, a
comparator for flexible matching, or any callable predicate at each position,
and these can be mixed:

```python
from cmd_mox import Any

cmd_mox.mock("git").with_matching_args("clone", Any()).returns(exit_code=0)
```

A value that is neither a string nor callable is rejected with
`ExpectationConfigurationError` when the expectation is configured. See
[Argument matchers (comparators)](usage-guide.md#argument-matchers-comparators)
for the available comparators and matching rules, and the
[argument matcher migration note](with-matching-args-migration-note.md) for
upgrading expectations that pass plain strings or invalid matcher values.

## Command double attributes and spy misuse

A `CommandDouble` is a plain slotted class. Attributes the class does not
declare raise `AttributeError`, so a misspelt method such as `assert_caled()`
fails as an ordinary attribute error rather than returning a typing-only
placeholder. Instances reject undeclared attributes and have no `__dict__`.
They also have no `__weakref__`, so `weakref.ref(double)` raises `TypeError`;
hold a strong reference instead.

The spy assertion helpers `assert_called()`, `assert_not_called()` and
`assert_called_with()` are only valid on spies. Calling one on a stub or mock
raises `TypeError`, because that is a usage error rather than a failed
assertion. On a spy, an unmet expectation still raises `AssertionError`.

`with_stdin()` accepts a predicate returning any object. The result is coerced
with `bool`, and an exception raised by the predicate counts as a non-match. See
[Spies and passthrough mode](usage-guide.md#spies-and-passthrough-mode) and
[Defining expectations](usage-guide.md#defining-expectations) for the full
contracts. The
[command double migration note](command-double-migration-note.md) explains how
to update code that catches `AssertionError` or holds weak references.

## Reading a verification failure

By default a mock answers a call with its configured response even when the
arguments, stdin, or environment cannot match its expectation. `verify()` then
reports the mismatch as `UnexpectedCommandError`, naming the expected and
actual calls. The exception is a call that supplies a different value for a key
set with `with_env()`: that conflict fails at invocation time, as the
[usage guide](usage-guide.md) describes, because replacing the supplied value
would hide the caller's mistake. This deferred behaviour keeps a test body
running to its own assertions. Verification stops at the first mismatch it
finds and reports that one, so fix it and rerun to reveal any further problems.

Opt into fail-fast handling when a mismatched call should fail where it
happens. Pass `fail_fast=True` to `CmdMox`, or enable it for pytest with
`--cmd-mox-fail-fast`, the `cmd_mox_fail_fast` ini option,
`@pytest.mark.cmd_mox(fail_fast=True)`, or an indirect fixture parameter such as
`{"fail_fast": True}`. A rejected call exits with status `1`, writes no
standard output, and prints a diagnostic such as:

```text
No mock expectation matches: git push (arguments ['push'] != ['status'])
```

The configured handler and canned response are not used, but the call is still
recorded, so `verify()` reports it as well. Only mismatches that need no
callback are rejected early: literal argument inequality, matcher arity,
unequal literal string matchers, and literal stdin inequality. Predicate and
regex matchers, environment constraints, call counts, and ordering remain
verify-time checks, so a call that might still match is never rejected.
Sensitive argument values are redacted in the diagnostic and in the
verification error. A call rejected at invocation time never echoes stdin
content; a deferred mismatch that verification reports may still show it, as
any verification failure does.

## Sensitive values in diagnostics

Diagnostics mask both sensitive environment values and credential-bearing
command arguments with `<redacted>`. Environment keys stay visible, so
segment-style names such as `DB_PWD`, `GITHUB_KEY`, and `DOCKER_AUTH_CONFIG`
are recognizable even when their values are hidden. The environment
classification is the same one recording redaction uses; the `*_SECRET`,
`*_TOKEN`, `*_PASSWORD`, and `*_API_KEY` families are covered too.

Argument masking recognizes credential-bearing options and headers (such as
`--token`, `--password`, `-u`, and `Authorization:`), URL userinfo,
credential-named query parameters, and embedded `KEY=value` assignments. It
keeps positions and option names visible so a mismatch still shows which
argument differed.

The guarantee covers conflict errors from `UnexpectedCommandError`, verifier
failures, spy assertion messages, strict replay misses and unconsumed-recording
reports, and the `repr` of an `Invocation`. Diagnostic masking does not change
matching, arity checks, predicate call counts, recorded data, or fixtures; only
the rendered message changes. Recording filters and scrubbers still apply
separately to fixture data. Both checks are heuristics, so a false negative is
possible for an unusual encoding; review fixtures and diagnostics before
sharing them. The [usage guide](usage-guide.md) covers the exact vocabulary,
and the
[design document](python-native-command-mocking-design.md#994-environment-values-in-error-diagnostics)
records which diagnostic paths the guarantee covers and which remain outside
it.

## Recording environment filtering

Recordings keep only a portable subset of the environment. Commands with a
known prefix keep that tool's variables, while any other command records just
the `env_allowlist` and `.with_env()` keys. `.with_env()` keys are recorded for
every command, including known-prefix commands, and a requested key is kept
even when its name looks sensitive. CmdMox internal keys are never recorded.
Review or scrub a fixture before committing it if an expectation passed a
secret through `.with_env()`. See
[decide what a recording keeps](usage-guide.md#decide-what-a-recording-keeps)
and the [v0.4.0 migration guide](v-0-4-0-migration-guide.md) before committing
a fixture or sharing one between machines.

## Go environment variables in recordings

Commands that use a name prefix, such as `git` and `GIT_*`, still record every
prefixed key that is not sensitive or on the system exclusion list. `go` is
different: it records only the documented Go toolchain and runtime variables
(`GOPATH`, `GOFLAGS`, `GOOS`, `GORACE`, and so on). Other names that merely
start with `GO`, such as `GOOGLE_CLOUD_PROJECT`, and `CGO_*` names, are no
longer recorded by default.

This change affects new recordings only. Fixtures already on disk keep the keys
they stored and still replay against those keys, so an old fixture can require
a variable the current filter would drop. To keep a key that the Go rule now
rejects, pass it in `env_allowlist` when starting the recording session:

```python
mox.spy("go").passthrough().record(
    "go-fixture.json", env_allowlist=["GOOGLE_CLOUD_PROJECT"]
)
```

The [usage guide](usage-guide.md#decide-what-a-recording-keeps) lists the full
rule set, including how requested keys interact with the sensitive-key and
system-key exclusions. The
[Go environment migration note](go-env-migration-note.md) summarizes the change
for teams upgrading shared fixtures.

## Recording durations

Recordings written by `.record()` store the real command's wall-clock duration
in `duration_ms` as a non-negative integer number of milliseconds. Earlier
releases stored a constant `0`. The interval runs from when CmdMox issues the
passthrough directive to when the shim reports the real command's result, so it
includes IPC and scheduling overhead as well as the command's own execution
time. A clock that moves backwards is clamped to zero rather than rejected.

This change affects new recordings only. Fixtures already on disk keep the
`duration_ms` values they stored, and the field is descriptive: it does not
affect replay, matching or verification. See
[automatic recording with `.record()`](usage-guide.md#automatic-recording-with-record)
for the full definition, and the
[recording duration migration note](recording-duration-migration-note.md) for
what changes in shared fixtures.

## Recording fixture durability

Fixture saves are atomic on POSIX: CmdMox writes a hidden sibling temporary
file, flushes it to stable storage, and renames it over the destination, so a
reader never sees a partial fixture. A failure before the rename leaves the
previous fixture byte-for-byte intact. An ordinary exception after the rename
raises `AtomicWriteError` with `target_replaced` true and leaves the new
fixture in place rather than rolling back; an interrupt such as
`KeyboardInterrupt` propagates unchanged after the same clean-up. New fixtures
are owner-only (`0o600`) on POSIX, whatever the process umask. See
[durability and permissions](usage-guide.md#durability-and-permissions) for the
full behaviour and the recommended `.gitignore` line for orphaned temporary
files. See the
[fixture durability migration note](fixture-durability-migration-note.md) for
what changes in existing fixtures and checkouts.

## Recording session lifecycle and concurrency

A recording session must be started before it is finalized. Finalizing an
unstarted session raises `LifecycleError` and writes nothing; earlier releases
wrote an empty fixture, which could replace a fixture that already existed.
Recording after finalization still raises `LifecycleError`.

Sessions are safe to share across threads. Concurrent `finalize()` calls write
one fixture and return the same `FixtureFile` when the save succeeds; a failed
save leaves the session finalized but uncached, so a later call builds and
writes again. Scrubbers run outside the session lock, may call back into the
session, and must be thread-safe when one session is shared. The session
assigns each recording's `sequence` in append order after scrubbing, so a
scrubber cannot reorder recordings, and a scrubber that raises discards the
recording without consuming a sequence number. See
[record safely from several threads](usage-guide.md#record-safely-from-several-threads).
The
[recording session lifecycle migration note](recording-session-lifecycle-migration-note.md)
lists the changes for existing sessions, scrubbers and command filters.

## Recording fixture schema versions

The fixture `version` uses `MAJOR.MINOR.PATCH`; legacy `1.0` values load as
`1.0.0`, and legacy components must be ASCII digits, so signs, underscores,
internal whitespace and non-ASCII digits are rejected. CmdMox tolerates minor
and patch differences within the same major version, while a higher major
version without a migration path raises `ValueError`. This compatibility is
one-way: earlier releases that require two-component versions cannot read
fixtures written with three components. See the
[schema versioning and migration guide](usage-guide.md#schema-versioning-and-migration)
for details.

When upgrading to a release that writes three-component fixture versions,
upgrade every CmdMox consumer before sharing newly written fixtures. Earlier
releases that require two-component versions cannot read them. Existing `1.0`
fixtures continue to load in the new release and normalize to `1.0.0`; see the
[fixture schema migration note](fixture-schema-migration-note.md) before
upgrading shared fixture workflows.

## Fixture schema validation

Fixture loading validates every required field and reports the JSON path that
failed, for example
`Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`.
Malformed fixtures now fail to load instead of being silently coerced. Three
fields are optional, and a missing `version` is still accepted as a legacy
document. See the
[fixture schema validation rules](usage-guide.md#fixture-schema-validation) for
the complete policy and the migration note for the changes to existing fixtures.

## Fixture file encoding

Fixture JSON is written and read as UTF-8 regardless of the process locale, and
one leading UTF-8 byte order mark is accepted on load. `FixtureFile.save()`
escapes non-ASCII values, so its output is pure ASCII and needs no conversion;
the cases to watch are a fixture whose file bytes are raw non-ASCII UTF-8,
which an older release reads with the locale encoding, and a legacy file in
another single-byte encoding such as `cp1252`, which decoding may reject or may
silently render as different text and which must be converted from its original
encoding. See the
[fixture encoding rules](usage-guide.md#fixture-file-encoding) and the
[fixture encoding migration note](fixture-encoding-migration-note.md).

A strict replay miss over the shim exits 1 with the message on stderr, and
verification reports nothing about that miss; it can still fail for another
reason. The [matching modes](usage-guide.md#matching-modes) caveat has the
detail.

## IPC payload migration

The domain classes no longer provide the previous IPC conversion methods.
Callers that used them must migrate to the wire functions listed in the
[IPC payload migration guide](usage-guide.md#ipc-payload-migration).

Strict decoding lives in `cmd_mox.ipc.wire`: `decode_response` replaces the
removed `request_from_payload` alias and the `validate_*` helpers, and rejects
a malformed payload instead of coercing it. See the
[IPC payload migration note](ipc-payload-migration-note.md) for the full list
of replacements.

## Handler environment overrides

Handlers read `with_env()` overrides from `Invocation.env`. CmdMox no longer
writes those overrides into `os.environ`, so a handler that reads the process
environment sees no injected value.

`temporary_env()` restores only the keys in its mapping. It provides no thread
isolation, so overlapping contexts that set the same key still race.

For upgrade steps, see the
[handler environment migration note](handler-environment-migration-note.md) and
the [fluent API reference](usage-guide.md#fluent-api-reference) for the full
`with_env()` behaviour.

## Shim stdin and IPC timeouts

`CMOX_IPC_TIMEOUT` defaults to five seconds when the IPC server starts inside
an active `EnvironmentManager`. A shim anchors one absolute budget from it at
start-up on both platforms, and capture of non-terminal stdin is bounded by
that budget for every kind of stream: once it is spent, the shim discards
partial input, does not contact the IPC server, prints
`IPC error: stdin read timed out after <timeout> seconds`, and exits with status
`1`. Whatever the capture leaves then covers the IPC exchange and the
passthrough report, and running the real passthrough command is charged to the
same budget even though it is not interrupted. On Windows a cancelled stdin
read, or a request cancelled mid-exchange, may take up to about one second
longer to clean up before the timeout is reported.

If a shim may inherit stdin that stays open, send EOF, close the pipe, or
redirect stdin from a source that is already complete. The shim now stops
waiting at the deadline, but a caller that never finishes an interactive
exchange still loses its input. For the precise timeout scope and error
behaviour, see the
[canonical `CMOX_IPC_TIMEOUT` guidance](usage-guide.md#environment-variables).

One IPC message may carry at most 8 MiB, and the POSIX server serves at most 64
clients at once. A larger request is not dispatched and receives no response
frame, so the shim fails with a controlled `IPC error: ...` diagnostic rather
than completing the exchange. A connection that arrives while 64 are already in
flight is closed the same way; a later connection attempt is admitted once one
of the 64 finishes. See the
[canonical IPC resource-bounds guidance](usage-guide.md#using-the-ipc-server-directly)
for the events that record each refusal.

Invalid non-empty requests receive a bounded error on stderr and exit with
status 1. An empty read, including a readiness probe that closes without a
request, is treated as a closed connection and gets no response frame. Other
connection failures and timeout expiry produce a controlled `IPC error: ...`
diagnostic and a non-zero exit. If passthrough reporting fails, the shim keeps
the real command's non-zero exit status.

## Passthrough handler failures

When a `passthrough_handler` registered through `IPCHandlers` raises, the
server reports the failure instead of running the callback's response. `stderr`
carries the exception message, or the exception class name when the message is
empty, `stdout` is empty, and the exit code is `1`. The dispatch record's
`error_category` is the original exception class, for example `ValueError`,
matching how invocation handler failures are reported.

A passthrough result that arrives when no handler is configured still fails with
`RuntimeError("Unhandled passthrough result for {id}")`, so its category
remains `RuntimeError`. Invocation handler failures are unchanged.

Earlier releases wrapped a failing passthrough callback in
`RuntimeError("Exception in passthrough handler for {id}: {message}")` and
recorded `RuntimeError` as the category. Code that matches that text or
category must change; see the
[passthrough handler error migration note](passthrough-handler-error-migration-note.md).

## Platform support

CmdMox supports Linux, macOS, and Windows. The `is_supported()`,
`unsupported_reason()`, and `skip_if_unsupported()` helpers classify a host
identifier against a table that is currently empty, so every recognized host is
reported as supported. Classification is not a runtime capability guarantee: a
host may still lack a usable IPC transport.

The `CMD_MOX_PLATFORM_OVERRIDE` environment variable and the helpers'
`platform` argument are deprecated. They affect classification only, never shim
generation or IPC transport selection. To test an unsupported host, monkeypatch
the classification table; to inspect Windows launchers on another host, patch
`IS_WINDOWS`. The [usage guide](usage-guide.md#platform-helpers) covers the
helpers, and the
[design document](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override)
records the decision.

## Shim creation and late registration

CmdMox writes a shim for every mocked command and puts the shim directory on
`PATH` while replay is active. On Linux and macOS the shim is a symlink named
after the command that resolves to the shared `shim.py` script. On Windows it
is a `name.cmd` batch launcher that runs `shim.py` with the current interpreter.

Registering a command while replay is already running creates its shim
immediately. A healthy shim is reused and left untouched: a live symlink to the
shim template, or a Windows launcher whose bytes match the generator exactly. A
dangling or foreign-targeted POSIX link is repaired. Any other entry at the
shim path is reported as `FileExistsError` instead of being overwritten, and an
unreadable launcher raises `shimgen.ShimInspectionError`. A failed late
registration removes only the name that registration added, so it can be
retried after the underlying problem is fixed.

Case-variant duplicate names are rejected on Windows. Other hosts, including
macOS volumes formatted case-insensitively, do not fold case for this check.

`create_shims` (previously `create_shim_symlinks`) remains available as a
low-level bulk creator for the session-private shim directory prepared at
replay start. On POSIX it replaces an existing symlink but raises
`FileExistsError` for an existing regular file; on Windows it replaces an
existing regular launcher.

Late registration through `CmdMox` or `shimgen.ensure_shim` preserves entries
only where the collision policy applies: a healthy shim is reused, and a
foreign regular entry on Windows or a non-symlink entry on POSIX raises
`FileExistsError`. A POSIX symlink that is dangling or points at another file
is repaired rather than preserved, and command registration before Windows
replay relies on the bulk creator, which can replace a regular launcher.
