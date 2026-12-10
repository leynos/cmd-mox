# Migrating from CmdMox 0.2 to 0.3.0

This guide covers upgrading a test suite from CmdMox 0.2 to 0.3.0. Changes that
can break a 0.2 suite come first, each with its fix; most suites need only a
few of them. Record and replay are new in 0.3.0, so the changes that affect
only pre-release record-mode builds from `main` follow separately, and the new
features close the guide. The [changelog](../CHANGELOG.md) lists every change
with links to the pull requests behind it.

CmdMox 0.3.0 is currently in beta. Installers skip pre-releases unless asked,
so request it explicitly with `python -m pip install "cmd-mox>=0.3.0b1"` or
`uv add --dev "cmd-mox>=0.3.0b1"`; the same requirement keeps working once
0.3.0 itself is released.

| Change                                                                           | Obligation           | Who is affected                                                        |
| -------------------------------------------------------------------------------- | -------------------- | ---------------------------------------------------------------------- |
| [Python 3.12 or newer](#python-312-or-newer-is-required)                         | Required             | Suites still running on Python 3.11                                    |
| [One argument expectation per double](#one-argument-expectation-per-double)      | Required if affected | Tests that call `with_args()` twice on one command                     |
| [Literal strings in `with_matching_args()`](#literal-strings-match-exactly)      | Required if affected | Tests that pass non-callable matchers other than strings               |
| [Validated and enforced counts](#counts-are-validated-and-enforced-on-spies)     | Required if affected | Tests that set `times()` on spies, or pass unusual counts              |
| [Ordering toggles take effect](#ordering-toggles-on-the-expectation-take-effect) | Required if affected | Tests that call `double.expectation.in_order()` or `any_order()`       |
| [Plain `CommandDouble`](#commanddouble-is-a-plain-class)                         | Required if affected | Code that catches spy misuse, sets ad hoc attributes, or weakrefs      |
| [Handler environment](#handlers-read-with_env-values-from-the-invocation)        | Required if affected | Handlers that read `with_env()` values from `os.environ`               |
| [Bounded standard input](#shims-stop-waiting-for-standard-input)                 | Required if affected | Code that runs commands with an open stdin pipe                        |
| [IPC payload functions](#ipc-values-no-longer-convert-themselves)                | Required if affected | Tools that build or parse IPC payloads by hand                         |
| [Passthrough handler errors](#passthrough-handler-failures-keep-their-class)     | Required if affected | Custom IPC servers with a `passthrough_handler`                        |
| [Diagnostic masking](#diagnostics-mask-more-and-use-one-token)                   | Required if affected | Tests that assert on the text of CmdMox errors                         |
| [IPC resource limits](#ipc-messages-and-clients-are-bounded)                     | Review               | Tools that send very large messages or hold many shims open            |
| [`create_shims` rename](#create_shim_symlinks-is-now-create_shims)               | Recommended          | Code that calls `create_shim_symlinks` or re-registers during replay   |
| [Platform override deprecation](#the-platform-override-is-deprecated)            | Recommended          | Code that sets `CMD_MOX_PLATFORM_OVERRIDE` or passes `platform=`       |
| [Moved internal names](#internal-names-moved)                                    | Required if affected | Code importing CmdMox private modules or the installed `tests` package |

_Table 1: Changes in CmdMox 0.3.0 that can break a 0.2 suite._

The obligation column says what an upgrade must do about each change:

- **Required**: every suite must act before upgrading.
- **Required if affected**: act only when the "who is affected" column
  describes the suite; otherwise nothing changes.
- **Review**: no code change is expected, but check the stated limit against
  the suite's usage.
- **Recommended**: the old form still works but warns; move off it before it
  is removed.

## Upgrade checklist

Work through these tasks in order. Each links to the section with the fix.

1. [ ] Move the test environment to Python 3.12 or newer
   ([details](#python-312-or-newer-is-required)).
2. [ ] Install the beta with `cmd-mox>=0.3.0b1` and run the suite once,
   unchanged, to see which of the following tasks apply.
3. [ ] Replace any second `with_args()` or `with_matching_args()` on one
   double with a single `runs()` handler
   ([details](#one-argument-expectation-per-double)).
4. [ ] Fix matcher, count, and ordering configuration errors reported at
   set-up:

   - [Literal strings match exactly](#literal-strings-match-exactly)
   - [Counts are validated and enforced on spies](#counts-are-validated-and-enforced-on-spies)
   - [Ordering toggles take effect](#ordering-toggles-on-the-expectation-take-effect)

5. [ ] Make handlers read `with_env()` values from `invocation.env`
   ([details](#handlers-read-with_env-values-from-the-invocation)).
6. [ ] Close or redirect standard input wherever a test now fails with
   `stdin read timed out` ([details](#shims-stop-waiting-for-standard-input)).
7. [ ] Update code that builds IPC payloads, wraps passthrough handler
   errors, or matches CmdMox error text:

   - [IPC payload functions](#ipc-values-no-longer-convert-themselves)
   - [Passthrough handler errors](#passthrough-handler-failures-keep-their-class)
   - [Diagnostic masking](#diagnostics-mask-more-and-use-one-token)

8. [ ] Replace deprecated names to silence `DeprecationWarning`
   ([`create_shims`](#create_shim_symlinks-is-now-create_shims),
   [platform override](#the-platform-override-is-deprecated)).
9. [ ] If pre-release record-mode fixtures are in use, work through
   [Changes for pre-release record-mode users](#changes-for-pre-release-record-mode-users).
10. [ ] Run the suite again; it should pass without CmdMox warnings.

## What does not change

These stay exactly as they were in 0.2, so no task above touches them:

- Registering the plugin with `pytest_plugins = ("cmd_mox.pytest_plugin",)`,
  the `cmd_mox` fixture, and its automatic replay-then-verify lifecycle.
- Mocks still answer a mismatched call and report it at verification;
  fail-fast mode is opt-in.
- Stubs are still never verified, and spies without an explicit count are
  still observers.
- The IPC payload format on the wire, and the `CMOX_IPC_SOCKET` and
  `CMOX_IPC_TIMEOUT` variables with their five-second default.
- The public names exported from `cmd_mox`, apart from the deprecated
  `create_shim_symlinks` alias.

## Changes for 0.2 users

### Python 3.12 or newer is required

CmdMox 0.3.0 uses Python 3.12 syntax and no longer installs on Python 3.11. Pip
on Python 3.11 keeps resolving to CmdMox 0.2.0, so an unchanged 3.11 suite
keeps working, but does not receive this release. Move the test environment to
Python 3.12 or newer before upgrading.

### One argument expectation per double

In 0.2, calling `with_args()` twice on one double silently kept the last call,
and mixing `with_args()` with `with_matching_args()` applied both. Both
patterns usually hid a mistake: a second expectation for a second call that
never actually took effect. CmdMox 0.3.0 raises `ExpectationConfigurationError`
at the second call, with a message showing both expectations.

A command that is called more than one way needs one double with a handler that
dispatches on the arguments:

<!-- tested-example: migration-one-handler -->

```python
import shutil
import subprocess


def handle_git(invocation):
    match invocation.args:
        case ["fetch"]:
            return "", "", 0
        case ["rev-parse", "HEAD"]:
            return "abc123\n", "", 0
        case unexpected:
            return "", f"unexpected git arguments: {unexpected}\n", 1


def test_two_git_calls(cmd_mox):
    git = cmd_mox.spy("git").runs(handle_git)

    subprocess.run([shutil.which("git"), "fetch"], check=True)
    head = subprocess.run(
        [shutil.which("git"), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout

    assert head == "abc123\n"
    assert [call.args for call in git.invocations] == [["fetch"], ["rev-parse", "HEAD"]]
```

The user's guide section
[Several calls to one command](users-guide.md#several-calls-to-one-command)
shows a fuller version.

### Literal strings match exactly

In 0.2, `with_matching_args()` accepted a plain string but then tried to call
it, so the expectation could never match. In 0.3.0 a string means "this exact
argument", and any other non-callable value, such as an integer, raises
`ExpectationConfigurationError` when the expectation is configured, naming the
command, the position, and the value's type.

Replace each invalid value with the string itself, with a comparator such as
`IsA(int)` or `Regex(...)`, or use `with_args()` when every argument is
literal. Literals previously wrapped in a comparator only to get an exact match
can be unwrapped:

<!-- tested-example: migration-literal-matchers -->

```python
import shutil
import subprocess

from cmd_mox import Any


def test_literal_and_comparator_mix(cmd_mox):
    # 0.2 needed Regex(r"^clone$") here; a literal string now does the job.
    cmd_mox.mock("git").with_matching_args("clone", Any()).returns()

    result = subprocess.run([shutil.which("git"), "clone", "https://example.com/repo.git"])

    assert result.returncode == 0
```

### Counts are validated and enforced on spies

`times(count)` and `times_called(count)` now check their argument when the
expectation is configured: `count` must be a non-negative `int`. A `bool`,
`float`, string, or `None` raises `TypeError`, and a negative number raises
`ValueError`. In 0.2 the same mistakes surfaced later as an `IndexError` or
`TypeError` from inside verification.

In 0.2, a count on a spy was accepted and then ignored. In 0.3.0 a spy that
sets a count explicitly has it verified, including `times(0)`. For each counted
spy, either keep the count and make the code produce exactly that many calls,
or remove it so the spy stays an observer and assert on `call_count` or
`invocations` instead. A spy without a count is unchanged, except that
`in_order()` places it in the ordered sequence (one call, unless a count says
otherwise).

### Ordering toggles on the expectation take effect

In 0.2, only `double.in_order()` affected verification;
`double.expectation.in_order()` and `double.expectation.any_order()` set a flag
that nothing read. Both forms now set the same flag, so a test that called the
expectation's methods may start enforcing (or relaxing) an order. If the test
intends a sequence, make the calls follow the order in which the doubles were
created; if not, remove the toggle or call `any_order()`.

With `max_journal_entries` set, `in_order()` must be applied to a stub before
its first call; applying it later raises `ExpectationConfigurationError`.
Configure ordering before exercising the code, or leave the journal unbounded.

### `CommandDouble` is a plain class

`CommandDouble` (and so every stub, mock, and spy) no longer forwards unknown
attributes through a typing-only proxy:

- A misspelt method such as `assert_caled()` raises `AttributeError` instead of
  returning a placeholder that raised `NotImplementedError` when called.
- Calling `assert_called()`, `assert_not_called()`, or `assert_called_with()`
  on a stub or mock raises `TypeError`, not `AssertionError`, because it is a
  usage mistake. Code that caught `AssertionError` around those calls should
  fix the double or also catch `TypeError`. An unmet expectation on a spy still
  raises `AssertionError`.
- Doubles use `__slots__`: assigning an undeclared attribute fails, and
  `weakref.ref(double)` raises `TypeError`. Keep ad hoc state in the test, and
  hold a strong reference instead of a weak one.
- `with_stdin()` predicates may return any object; the result is treated as
  true or false, and a predicate that raises counts as a non-match.

### Handlers read `with_env()` values from the invocation

In 0.2, CmdMox wrapped each handler call in `temporary_env()`, writing the
double's `with_env()` values into the test process's `os.environ` and then
restoring a snapshot of the whole environment. Handlers run on concurrent IPC
threads, so those snapshots could interleave and leak or discard variables.

In 0.3.0 handlers find the values in `invocation.env`, and `os.environ` is left
alone. A handler that read `os.environ` must read the invocation instead:

<!-- tested-example: migration-handler-env -->

```python
import os
import shutil
import subprocess

from cmd_mox import Response


def handler(invocation):
    return Response(stdout=invocation.env.get("HELLO", ""))


def test_handler_reads_the_invocation(cmd_mox):
    cmd_mox.stub("greet").with_env({"HELLO": "world"}).runs(handler)

    result = subprocess.run([shutil.which("greet")], capture_output=True, text=True, check=True)

    assert result.stdout == "world"
    assert "HELLO" not in os.environ
```

`temporary_env(mapping)` itself now restores only the keys in its mapping, so
changes to other variables made inside the context survive. It still provides
no thread isolation. Canned responses are unaffected: they still carry the
values to the shim.

### Shims stop waiting for standard input

A shim reads standard input until end of file whenever it is not a terminal. In
0.2 that read had no limit, so a caller that left a pipe open hung the test. In
0.3.0 the read is bounded by `CMOX_IPC_TIMEOUT` (five seconds by default) on
every platform. When the deadline passes, the shim discards the partial input,
does not contact the test process, prints
`IPC error: stdin read timed out after <timeout> seconds`, and exits with status
`1`.

A test that used to hang now fails quickly with that message. The fix is the
same as before: make sure the command's input ends. Pass
`stdin=subprocess.DEVNULL` when no input is intended, or `input=...` when it is:

<!-- tested-example: migration-close-stdin -->

```python
import shutil
import subprocess


def test_input_is_closed(cmd_mox):
    cmd_mox.mock("tool").with_stdin("").returns(stdout="done\n")

    result = subprocess.run(
        [shutil.which("tool")], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True
    )

    assert result.stdout == "done\n"
```

The timeout is now one budget that a shim fixes when it starts, on every
platform: input capture, the exchange with the test process, and reporting a
passthrough result all spend from it, and a passthrough command's running time
is charged to it too. On Windows a cancelled read or exchange may take up to
about a second longer to clean up.
[Environment variables](users-guide.md#environment-variables) has the full
description.

### IPC values no longer convert themselves

`Invocation`, `Response`, `PassthroughRequest`, and `PassthroughResult` are
still importable from `cmd_mox.ipc` (and `Invocation` and `Response` from
`cmd_mox`), but their JSON conversion methods have moved to functions in
`cmd_mox.ipc.wire`. The payload format itself is unchanged.

| 0.2 method                       | 0.3.0 replacement                   |
| -------------------------------- | ----------------------------------- |
| `invocation.to_dict()`           | `invocation_to_payload(invocation)` |
| `response.to_dict()`             | `response_to_payload(response)`     |
| `Response.from_payload(payload)` | `decode_response(payload)`          |
| `request.to_dict()`              | `passthrough_to_payload(request)`   |
| `result.to_dict()`               | `passthrough_to_payload(result)`    |

_Table 2: Replacements for the removed IPC conversion methods._

Decoding is now strict. `decode_invocation`, `decode_response`,
`decode_passthrough_request`, and `decode_passthrough_result` raise
`cmd_mox.ipc.wire.WireFormatError` for a wrong type, a missing or unknown
field, or a malformed passthrough directive, instead of coercing or silently
dropping values; the message names the field and expected type, never the value.
`response_from_payload` remains as an alias of `decode_response`.
`request_from_payload` and the `json_utils.validate_invocation_payload` and
`validate_passthrough_payload` helpers are gone; use the `decode_*` functions.

<!-- tested-example: migration-wire-functions -->

```python
from cmd_mox.ipc import Invocation, Response
from cmd_mox.ipc.wire import decode_response, invocation_to_payload, response_to_payload

payload = invocation_to_payload(Invocation(command="git", args=["status"], stdin="", env={}))
assert payload["command"] == "git" and payload["args"] == ["status"]

response = Response(stdout="clean\n", exit_code=0)
assert decode_response(response_to_payload(response)) == response
```

### Passthrough handler failures keep their class

In 0.2, an exception raised by a `passthrough_handler` registered through
`IPCHandlers` was wrapped in
`RuntimeError("Exception in passthrough handler for <id>: <message>")`, so
dispatch records always reported `RuntimeError`. In 0.3.0 the original
exception is reported: the failure response carries its message on `stderr`
with exit status `1`, and the dispatch record's `error_category` is its real
class. Calling `handle_passthrough_result()` directly now lets the original
exception propagate.

Change `except RuntimeError` clauses around direct calls to catch the real
exception class, and stop matching the old wrapper text. A passthrough result
that arrives with no handler configured still fails with
`RuntimeError("Unhandled passthrough result for <id>")`.

### Diagnostics mask more, and use one token

In 0.2, error messages hid environment values for keys containing `SECRET`,
`TOKEN`, `API_KEY`, or `PASSWORD`, using `***`, while `Invocation.__repr__` used
`<redacted>`. In 0.3.0:

- Segment-style names such as `DB_PWD`, `GITHUB_KEY`, and
  `DOCKER_AUTH_CONFIG` are masked too.
- Credential-bearing command arguments are masked as well: options and headers
  such as `--token`, `--password`, `-u`, and `Authorization:`, passwords in
  URLs, credential-named query parameters, and `KEY=value` assignments.
- Every message uses the single token `<redacted>`.
- Masking covers `UnexpectedCommandError` messages, verifier failures, spy
  assertions, replay diagnostics, and `Invocation.__repr__`.

Only the message text changes. A test that matches the full text of a CmdMox
error containing such a value needs its expected text updated, including any
`***` it expected. The user's guide lists
[the full rules](users-guide.md#sensitive-values-in-diagnostics).

### IPC messages and clients are bounded

In 0.2 neither transport limited message size or concurrency. In 0.3.0 both
accept messages of at most 8 MiB and serve at most 64 clients at once. An
oversized request, or a connection beyond the 64th, is closed without a reply,
so the shim fails with an `IPC error: ...` diagnostic; a later connection is
admitted once a slot frees up. Ordinary tests stay far inside these limits.

On the server side, `TimeoutConfig.timeout` is now one budget per connection,
shared by reading the request and delivering the reply, and `accept_timeout` is
documented as the accept loop's polling interval rather than a limit on
clients; on Unix it bounds how quickly an idle `stop()` is noticed.

### `create_shim_symlinks` is now `create_shims`

The low-level shim generator is renamed `create_shims`, because Windows shims
are `.cmd` launchers rather than symbolic links. `create_shim_symlinks` remains
as an alias that emits
`DeprecationWarning: create_shim_symlinks is deprecated; use create_shims instead`;
update imports and calls:

<!-- tested-example: migration-create-shims -->

```python
import os
import tempfile
from pathlib import Path

# Before (0.2): from cmd_mox import create_shim_symlinks
from cmd_mox import create_shims

shim_dir = Path(tempfile.mkdtemp())
create_shims(shim_dir, ["git"])

shim = shim_dir / ("git.cmd" if os.name == "nt" else "git")
assert shim.exists()
```

Registering a command while replay is running is also stricter about what
already sits at the shim's path. A healthy shim is reused untouched, and a
dangling POSIX link is repaired, but any other entry raises `FileExistsError`
instead of being overwritten, and an unreadable Windows launcher raises
`cmd_mox.shimgen.ShimInspectionError`. Command names that differ only in case
are rejected on Windows. A failed late registration removes only the name it
added, so it can be retried once the cause is fixed.

### The platform override is deprecated

`CMD_MOX_PLATFORM_OVERRIDE` (exported as `PLATFORM_OVERRIDE_ENV`) and the
`platform` argument of `is_supported()`, `unsupported_reason()`, and
`skip_if_unsupported()` now emit `DeprecationWarning`. They only ever changed
the support classification, never shim generation or the IPC transport, and
they will be removed in a future release. To test an unsupported host,
monkeypatch `cmd_mox.platform._UNSUPPORTED_PLATFORMS`; to inspect Windows
launchers elsewhere, patch `cmd_mox._path_utils.IS_WINDOWS`. See
[design decision 8.13](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override).

### Internal names moved

These names were never part of the documented API, but were importable:

- `RobustRmtreeError` moved from `cmd_mox.environment` to `cmd_mox.fs_retry`.
- `SENSITIVE_ENV_KEY_TOKENS` moved from `cmd_mox.expectations` to
  `cmd_mox.domain`.
- `cmd_mox.ipc.models` now re-exports the domain values from `cmd_mox.domain`;
  imports through `cmd_mox.ipc` are unaffected.
- The internal `execute_handler()` no longer accepts an `overrides` argument;
  pass the values through `Invocation.env`.
- The installed distribution no longer contains top-level `tests`, `scripts`,
  or `examples` packages. The 0.2.0 wheel installed a `tests` package by
  mistake; code that imported from it must vendor what it needs.

## Changes for pre-release record-mode users

Record and replay are new in 0.3.0, so a suite upgrading from the 0.2.0 release
has no fixtures to migrate and can skip this section. Builds from `main` before
the release behaved differently in the ways below.

### Fixture versions and validation

Earlier builds wrote a two-part `version` such as `1.0`. CmdMox 0.3.0 writes
`1.0.0`, still reads `1.0` (normalizing it to `1.0.0`), and tolerates minor and
patch differences within a major version. Legacy version parts must be plain
ASCII digits; signs, underscores, spaces, and non-ASCII digits are rejected.
Compatibility runs one way: a build that requires two-part versions cannot read
a fixture written by 0.3.0. Upgrade every consumer of a shared fixture before
sharing fixtures written by 0.3.0, keep a copy of existing fixtures, and do not
expect a lossless downgrade.

Loading is also strict now. A fixture that omits a required key, such as
`recordings`, `scrubbing_rules`, a rule's `applied_to`, or an invocation field
like `stdin` or `duration_ms`, fails with `ValueError` naming the path, for
example
`Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`,
instead of being filled with a default. Add the missing key or fix the value's
type. Only `metadata.test_module`, `metadata.test_function`, and a rule's
`description` may be missing or `null`.

### Fixture encoding and durability

Fixtures are now read and written as UTF-8 whatever the locale, and a leading
byte order mark is accepted. The writer escapes non-ASCII text, so fixtures it
writes need no conversion. A hand-edited fixture in another encoding, such as
`cp1252`, must be decoded from that encoding and re-saved; check the values
after re-saving, because a successful load does not prove the text is right.

Saves are atomic on POSIX. A save that fails before the new fixture replaces
the old one leaves the previous fixture intact; one that fails afterwards (for
example while flushing the directory) leaves the new fixture in place and
raises an `OSError` whose `target_replaced` attribute is true. New fixtures are
owner-only (`0o600`) on POSIX, so a workflow that reads freshly recorded
fixtures as another user must adjust the mode afterwards; committed fixtures
are unaffected. Fixture bytes now use LF on Windows too, so a byte-for-byte
comparison with a Windows-recorded fixture changes once on its first re-save.
Add `.*.tmp` to `.gitignore` in repositories that record fixtures, in case a
killed process leaves a temporary file behind.

### What recordings keep

Earlier builds recorded the whole environment, minus system and sensitive keys,
for any command without a known prefix. 0.3.0 records only variables named in
`env_allowlist` or requested with `.with_env()` for such commands, so host
names, paths, and session identifiers no longer reach `env_subset`.
`.with_env()` keys are now recorded for every command, even when their names
look sensitive, so review fixtures for secrets passed that way. `go` records an
exact list of Go's own variables (`GOPATH`, `GOFLAGS`, `GOOS`, and so on)
instead of every name starting with `GO`, so `GOOGLE_CLOUD_PROJECT` and `CGO_*`
are no longer recorded by default.

Existing fixtures keep what they stored and still replay where those values are
present. Strict replay requires every stored `env_subset` pair, so a fixture
full of host data usually fails on another machine; re-record it, and allowlist
any variable that genuinely matters:

<!-- tested-example: migration-rerecord -->

```python
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cmd_mox import CmdMox
from cmd_mox.record import FixtureFile

fixture_path = Path(tempfile.mkdtemp()) / "greet.json"
os.environ["CMOX_REAL_COMMAND_greet"] = sys.executable
os.environ["GREET_SETTING"] = "portable"

with CmdMox() as mox:
    mox.spy("greet").passthrough().record(fixture_path, env_allowlist=["GREET_SETTING"])
    mox.replay()
    subprocess.run([shutil.which("greet"), "-c", "print('hi')"], capture_output=True, stdin=subprocess.DEVNULL)

(recording,) = FixtureFile.load(fixture_path).recordings
assert recording.env_subset == {"GREET_SETTING": "portable"}
```

Replaying with `strict=False` is a stop-gap only: it also stops requiring
standard input to match.

### Recording durations

`.record()` now stores each call's real duration in `duration_ms`; earlier
builds wrote `0`. Replay and matching ignore the field. Replace any assertion
that a fresh recording has `duration_ms == 0` with `duration_ms >= 0`, and
avoid comparing whole fixture files byte for byte.

### Recording sessions

- `RecordingSession.finalize()` on a session that was never started raises
  `LifecycleError` and writes nothing; earlier builds wrote an empty fixture
  that could replace a real one. Start every session before finalizing it.
- `command_filter` matches command names case-insensitively, so `"GIT"` now
  matches `git`. `None` and `[]` both record everything; an empty-string entry
  matches only an empty command name.
- Sessions are safe to share between threads: concurrent `finalize()` calls
  write one fixture and return the same object. Scrubbers run outside the
  session's lock and must be thread-safe when a session is shared; a scrubber
  that raises discards that recording.
- `RecordingSession.record()` accepts `explicit_keys=` for variables requested
  for that call, as `.with_env()` does.

## Common errors and fixes

| Error after upgrading                                                                                   | Cause                                                      | Fix                                                                                                        |
| ------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `ExpectationConfigurationError: Command 'x' already has args=[...]; cannot set args=[...]`              | A second argument expectation on one double                | Use one `runs()` handler ([details](#one-argument-expectation-per-double))                                 |
| `ExpectationConfigurationError: Command 'git' matcher at position 0 must be a str or callable, got int` | A non-callable matcher                                     | Pass a string, a comparator, or use `with_args()` ([details](#literal-strings-match-exactly))              |
| `TypeError: count must be an integer` or `ValueError: count must be >= 0`                               | An invalid `times()` count                                 | Pass a non-negative `int` ([details](#counts-are-validated-and-enforced-on-spies))                         |
| `UnfulfilledExpectationError` or `UnexpectedCommandError` for a spy                                     | A spy count that 0.2 ignored is now verified               | Fix the count or remove it ([details](#counts-are-validated-and-enforced-on-spies))                        |
| `TypeError: assert_called() is only valid for spies`                                                    | A spy assertion on a stub or mock                          | Use a spy ([details](#commanddouble-is-a-plain-class))                                                     |
| `AttributeError: 'CommandDouble' object has no attribute ...`                                           | A misspelt method or an ad hoc attribute                   | Fix the name, or keep the state in the test ([details](#commanddouble-is-a-plain-class))                   |
| `IPC error: stdin read timed out after 5 seconds`                                                       | A command's standard input never reached end of file       | Pass `stdin=subprocess.DEVNULL` or `input=...` ([details](#shims-stop-waiting-for-standard-input))         |
| `WireFormatError: stdout must be a string`                                                              | A hand-built payload with a wrong type                     | Build payloads with the `cmd_mox.ipc.wire` functions ([details](#ipc-values-no-longer-convert-themselves)) |
| `ValueError: Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`                  | A pre-release fixture missing a field or with a wrong type | Add the field or fix its type ([details](#fixture-versions-and-validation))                                |

_Table 3: Errors a 0.2 suite may meet after upgrading, and their fixes._

## New in 0.3.0

None of these needs a change to existing tests:

- **Record and replay.** `.passthrough().record(path)` saves real command
  output to a versioned JSON fixture, and `.replay(path)` answers from it in
  later runs. Verification fails if a replayed fixture has unused recordings.
  Start with
  [Record and replay fixtures](users-guide.md#record-and-replay-fixtures).
- **Fail-fast mode.** `CmdMox(fail_fast=True)`, `--cmd-mox-fail-fast`, the
  `cmd_mox_fail_fast` ini option, or `@pytest.mark.cmd_mox(fail_fast=True)`
  rejects a mismatched mock call where it happens instead of answering it. The
  default is unchanged. See
  [Fail fast on a mismatched mock call](users-guide.md#fail-fast-on-a-mismatched-mock-call).
- **Verification survives a bounded journal.** `max_journal_entries` now caps
  only the diagnostic `journal`; verification keeps its own record, so an
  evicted unexpected call is still reported.
- **`ExpectationConfigurationError`** is exported from `cmd_mox`.
- **`lifecycle_hint`.** `CmdMox(lifecycle_hint=...)` appends guidance to
  `LifecycleError` messages; the pytest plugin uses it to explain its own
  lifecycle switches.
- **Idempotent `replay()`.** Calling `replay()` again while already replaying
  does nothing, instead of raising.
- **Sturdier clean-up.** The fixture preserves `KeyboardInterrupt` and
  `SystemExit` raised during a test and still cleans up, and file removal now
  handles dangling symbolic links and Windows read-only files.
